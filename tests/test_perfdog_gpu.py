"""Synthetic interoperability fixtures. No device, service or PerfDog binaries."""

from contextlib import closing, redirect_stdout
import csv
import io
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools import read_perfdog_gpu as reader
if __package__:
    from .test_metrics import app, field, gpu, hub
else:
    from test_metrics import app, field, gpu, hub


class Message(SimpleNamespace):
    def HasField(self, key):
        return hasattr(self, key)


class PerfDogTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def recording(self, content):
        path = self.root / "recording.pd"
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("frame.data", content)
            archive.writestr("trace.data", b"ignored")
        return path

    def test_pd_to_session_and_gpu_only_replay(self):
        graph = field(1, b"GPU General") + field(3, 4)
        for i, (key, aliases) in enumerate(gpu.NAMES.items()):
            series = field(1, aliases[0].encode())
            # Zero X omitted, second point encoded first.
            series += field(2, field(1, 2500000000) + field(3, 10.5 + i) + field(5, 2))
            series += field(2, field(2, 0))
            graph += field(2, series)
        path = self.recording(field(25, field(1, graph) + field(1, graph + field(4, 2))))
        target, raw = self.root / "replay.json", self.root / "original.csv"
        with redirect_stdout(io.StringIO()):
            self.assertEqual(reader.main([str(path), "--csv", str(raw), "--json", str(target),
                                          "--time-unit", "ns"]), 0)
        with raw.open(encoding="utf-8-sig", newline="") as file:
            rows = list(csv.DictReader(file))
        self.assertEqual(len(rows), 2 * len(gpu.METRICS))
        self.assertEqual((rows[0]["time_raw"], rows[0]["sample_count"]), ("2500000000", "2"))
        replay = hub()
        replay.replay_meta, replay.replay_series = app.load_session(target)
        snap = replay.snapshot(all_data=True)
        self.assertEqual(set(snap["gpu_counter_names"]), set(gpu.METRICS))
        self.assertEqual(snap["elapsed_s"], 2.5)
        self.assertFalse(snap["series"]["fps"])
        for i, key in enumerate(gpu.METRICS):
            self.assertEqual(snap["series"][key], [[0, 0], [2500, 10.5 + i]])

    def test_fixed_wrappers_present_zero_and_missing(self):
        shader = field(1, field(1, 777)) + field(2, b"")
        memory = field(1, field(1, 64)) + field(3, field(1, 0.5))
        path = self.recording(field(1, field(1, 899) + field(39, shader) + field(38, memory))
                              + field(1, field(39, field(1, field(1, 12)))))
        rows = list(reader.recording_rows(path))
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[1].name, "readTotal")
        self.assertEqual(reader.replay(rows, "ns")["series"],
                         {"gpu_fragments_shaded_per_s": [[0, 0]]})

    def test_cache_numeric_only_and_no_writes(self):
        path = self.root / "test #1.db"
        with closing(sqlite3.connect(str(path))) as db:
            db.execute('CREATE TABLE DynamicData(time, dataType, "group", category, key, unit, data, sampleCount)')
            for blob in (field(1, 0), field(2, 3.75), field(3, b"12"), field(2, float("nan")),
                         b"\x08\xff", b"\x00", b""):
                db.execute('INSERT INTO DynamicData VALUES (1234,0,1,"GPU","TexL1 Cache Miss","%",?,2)',
                           (blob,))
            db.commit()
        original = path.read_bytes()
        rows = list(reader.cache_rows(path))
        self.assertEqual([row.value for row in rows], [0, 3.75])
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual(list(self.root.iterdir()), [path])
        with self.assertRaises(FileExistsError):
            reader.write_csv(path, rows)
        path.with_suffix(".db-wal").write_bytes(b"not a snapshot")
        with self.assertRaises(ValueError):
            list(reader.cache_rows(path))

    def test_empty_recording_does_not_create_files(self):
        path = self.recording(field(25, b""))
        target = self.root / "empty.csv"
        with redirect_stdout(io.StringIO()):
            self.assertEqual(reader.main([str(path), "--csv", str(target)]), 1)
        self.assertFalse(target.exists())

    def test_missing_units_use_only_unique_descriptors_in_same_group(self):
        path = self.root / "units.db"
        with closing(sqlite3.connect(str(path))) as db:
            db.execute('CREATE TABLE DynamicData(time, dataType, "group", category, key, unit, data, sampleCount)')
            db.execute('CREATE TABLE DynamicCategoryInfo(categoryId, category, dataType, "group")')
            db.execute('CREATE TABLE DynamicKeyInfo(key, unit, belongingCategoryId)')
            for group, units in enumerate([["MB/s"], ["KB/s", "B/s"]]):
                db.execute('INSERT INTO DynamicCategoryInfo VALUES (?, "GPU", 0, ?)', (group, group))
                for unit in units:
                    db.execute('INSERT INTO DynamicKeyInfo VALUES ("GPU 读取带宽", ?, ?)', (unit, group))
                db.execute('INSERT INTO DynamicData VALUES (123,0,?,"GPU","GPU 读取带宽",NULL,?,1)',
                           (group, field(1, 32)))
            db.commit()
        rows = sorted(reader.cache_rows(path))
        self.assertEqual([row.unit for row in rows], ["MB/s", ""])
        self.assertEqual(reader.replay(rows, "ms")["series"], {"gpu_read_bytes_per_s": [[0, 32e6]]})

    def test_units_and_counter_identity(self):
        row = reader.Sample(50, 0, "GPU", "GPU 读取带宽", "MB/s", 2)
        self.assertEqual(reader.replay([row], "ms")["series"], {"gpu_read_bytes_per_s": [[0, 2e6]]})
        for invalid in (row._replace(unit="Mb/s"), row._replace(unit=""),
                        row._replace(name="GPU Frequency", unit="MHz"),
                        row._replace(name="Vertices Shaded / Second", unit=""),
                        row._replace(name="Texture L2 Cache Miss", unit="%"),
                        row._replace(name="TexL1 Cache Miss", unit="%", value=125)):
            with self.assertRaises(ValueError):
                reader.replay([invalid], "ms")
        with self.assertRaises(ValueError):
            reader.replay([row, row._replace(group=1)], "ms")

    def test_callback_uses_descriptor_units_and_filters_other_types(self):
        rows = []
        callback = reader.ServiceReader(rows.append)
        callback(Message())
        desc = Message(type=0, group=7, category="GPU General",
                       key=[Message(key="TexL1 Cache Miss", unit="%")])
        batch = Message(dynamicInfo=[desc], dynamicData=[])
        event = Message(androidPerfData=Message(dynamicDataList=batch))
        callback(event)
        value = Message(WhichOneof=lambda _: "doubleValue", doubleValue=1.5)
        entry = Message(time=123, type=0, group=7, category=desc.category, unit="",
                        key=desc.key[0].key, value=value)
        batch.dynamicInfo = []
        batch.dynamicData = [entry, Message(type=1)]
        callback(event)
        self.assertEqual(rows, [reader.Sample(123, 7, "GPU General", "TexL1 Cache Miss", "%", 1.5)])

    def test_qcom_preclipped_callback_and_explicit_units(self):
        rows = []
        basic = Message(time=123, preClippedPolygonsPerSecond=Message(value=42000))
        reader.ServiceReader(rows.append)(Message(androidPerfData=Message(qcomGpuCounterBasic=basic)))
        self.assertEqual(reader.replay(rows, "ms")["series"], {app.POLYGON_RATE: [[0, 42000]]})
        for bad in ("vertices/s", "triangles/frame", "instructions/s"):
            with self.assertRaises(ValueError):
                reader.replay([rows[0]._replace(unit=bad)], "ms")

    def test_sdk_cache_has_different_wrapper_and_keeps_zero(self):
        rows = []
        reader_obj = reader.ServiceReader(rows.append)
        desc = Message(type=0, group=3, category="GPU General", key=[])
        device = Message(get_available_types=lambda: ([], [desc, Message(type=3)]))
        self.assertEqual(reader_obj.describe(device), [desc])
        shader = Message(time=123, fragmentsShadedPerSecond=Message(value=0))
        reader_obj.on_cache(Message(AndroidPerfData=Message(qcomGpuCounterShader=shader)))
        self.assertEqual(rows, [reader.Sample(123, -1, "QComGpuCounterShader",
                                              reader.FRAGMENTS, "fragments/s", 0)])

    def test_open_pd_in_ui_creates_editable_copy_only(self):
        path = self.recording(field(1, field(39, field(2, field(1, 345)))))
        original = path.read_bytes()
        ui = app.NativeFPSApp.__new__(app.NativeFPSApp)
        ui.hub = hub()
        ui.data_dir = str(self.root)
        ui._busy = False
        ui.filedialog = Mock()
        ui.filedialog.askopenfilename.return_value = str(path)
        ui.status_var, ui._open_history_file = Mock(), Mock()
        ui._async = lambda work, done: done(work(), None)
        ui._choose_history_file()
        target = Path(ui._open_history_file.call_args[0][0])
        self.assertNotEqual(path, target)
        self.assertEqual(target.suffix, ".json")
        self.assertEqual(app.load_session(target)[1]["gpu_fragments_shaded_per_s"], [[0, 345]])
        self.assertEqual(path.read_bytes(), original)
        with self.assertRaises(FileExistsError):
            app.perfdog_gpu.import_recording(path, target)

    def test_invalid_feed_records_and_times(self):
        source = app.gpu_feed.LiveCounters("unused", "a")
        source.started_ms = 10000
        def read(device, t, values):
            return source._read(json.dumps(dict(device=device, t_ms=t, values=values)), 22000)
        good = {"gpu_cycles_per_s": 0}
        for args in [("b", 22000, good), ("a", 10001, good), ("a", 23000, good),
                     ("a", 22000, {"gpu_tex_l1_miss_pct": 110, "gpu_freq": 13,
                                    "gpu_cycles_per_s": -1, "gpu_ps_instructions_per_s": True,
                                    "gpu_read_bytes_per_s": float("nan")})]:
            self.assertIsNone(read(*args))
        self.assertIsNone(source._read(b"bad", 22000))
        self.assertEqual(read("a", 22000, good), (22000, good))
        self.assertIsNone(read("a", 22000, good))
        self.assertIsNone(read("a", 21999, good))
        self.assertIsNotNone(read("a", 22000, {"gpu_tex_l1_miss_pct": 12}))

    def wait_for(self, condition):
        deadline = time.monotonic() + 3
        while not condition():
            if time.monotonic() >= deadline:
                self.fail("GPU worker did not deliver the expected update")
            time.sleep(0.015)

    def start_feed(self, path):
        h = hub()
        h.gpu_feed_path, h.gpu_device_id = str(path), "serial-1"
        h.running = True
        self.addCleanup(h._join_gpu_counters)
        self.addCleanup(h.stop)
        with patch.object(gpu, "GpuCounters", side_effect=AssertionError("no second producer")):
            h._start_gpu_counters()
        self.wait_for(lambda: "已打开" in h.gpu_monitor.note)
        return h

    def test_real_file_follow_pause_resume_and_complete_lines(self):
        path = self.root / "telemetry.jsonl"
        key = "gpu_cycles_per_s"
        def line(v):
            return json.dumps({"device": "serial-1", "t_ms": time.time()*1000,
                               "values": {key: v}}).encode() + b"\n"
        with path.open("wb", buffering=0) as out:
            out.write(line(999))
            h = self.start_feed(path)
            payload = line(1)
            out.write(payload[:-1])
            time.sleep(0.15)
            self.assertFalse(h.gpu_points[key])
            out.write(payload[-1:])
            self.wait_for(lambda: h.gpu_points[key])
            h.paused = True
            out.write(line(2))
            self.wait_for(lambda: h.gpu_monitor.last[key] > h.gpu_points[key][0][0])
            h.paused = False
            out.write(line(3))
            self.wait_for(lambda: len(h.gpu_points[key]) == 2)
            h.stop()
            worker = h._gpu_thread
            h._join_gpu_counters()
            self.assertFalse(worker.is_alive())
            self.assertEqual([v for _, v in h.gpu_points[key]], [1, 3])

    def test_feed_stall_recovers_without_filling_gaps(self):
        path = self.root / "resumed.jsonl"
        key = "gpu_tex_l1_miss_pct"
        with app.gpu_feed.Writer(path, "serial-1") as writer:
            h = self.start_feed(path)
            writer.write({key: 12.5})
            self.wait_for(lambda: h.gpu_points[key])
            clock = Mock(wraps=time)
            clock.monotonic.return_value = time.monotonic() + 12
            with patch.object(app.gpu_feed, "time", clock):
                self.wait_for(lambda: "10 秒" in h.gpu_monitor.note)
                self.assertEqual(len(h.gpu_points[key]), 1)
                writer.write({key: 0})
                self.wait_for(lambda: len(h.gpu_points[key]) == 2)
                self.assertNotIn("10 秒", h.gpu_monitor.note)
            self.assertEqual([v for _, v in h.gpu_points[key]], [12.5, 0])

    def test_authorized_callback_to_live_snapshot_save_replay_and_export(self):
        path = self.root / "service.jsonl"
        device = Message(uid=lambda: "serial-1", get_available_types=lambda: ([], []))
        batch = Message(dynamicInfo=[], dynamicData=[])
        for i, names in enumerate(gpu.NAMES.values()):
            scalar = Message(WhichOneof=lambda _: "doubleValue", doubleValue=i * 1.5)
            batch.dynamicData.append(Message(type=0, key=names[0], group=1, category="GPU",
                                             time=1000, unit="", value=scalar))
        packet = Message(androidPerfData=Message(dynamicDataList=batch))
        with reader.live_reader(device, path) as receive:
            h = self.start_feed(path)
            receive(packet)
            receive(packet)
            self.wait_for(lambda: all(h.gpu_points.values()))
            ui = app.NativeFPSApp.__new__(app.NativeFPSApp)
            ui.hub, ui.chart_tags, ui.interval_marks = h, [], []
            meta, series = ui._session_payload()
            self.assertEqual(meta["gpu_counter_source"], "local_feed")
            self.assertEqual(len(path.read_text(encoding="utf8").splitlines()), len(gpu.METRICS))
            target = self.root / "session.json"
            app.save_session(target, meta, series)
            replay = hub()
            replay.replay_meta, replay.replay_series = app.load_session(target)
            snap = replay.snapshot(all_data=True)
            self.assertEqual(snap["gpu_counter_source"], "local_feed")
            rows = list(csv.DictReader(io.StringIO(app.export_csv(replay))))
            for i, key in enumerate(gpu.METRICS):
                self.assertEqual([v for _, v in snap["series"][key]], [i * 1.5])
                self.assertEqual([float(r[key]) for r in rows if r[key]], [i * 1.5])


if __name__ == "__main__":
    unittest.main()
