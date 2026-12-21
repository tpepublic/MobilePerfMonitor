"""Bundled pymobiledevice3 CLI for MobilePerfMonitor's iOS collector."""

import json
import os
import sys

from pymobiledevice3.__main__ import main


async def monitor_all(serial, bundle_id, initial_pid, interval_ms):
    """Stream all DVT metrics over one iOS 17+ tunnel and one DVT connection."""
    import asyncio
    import dataclasses
    from contextlib import AsyncExitStack

    from pymobiledevice3.remote.userspace_tunnel import UserspaceRsdTunnel
    from pymobiledevice3.services.dvt.instruments.dvt_provider import DvtProvider
    from pymobiledevice3.services.dvt.instruments.graphics import Graphics
    from pymobiledevice3.services.dvt.instruments.network_statistics import NetworkStatistics
    from pymobiledevice3.services.dvt.instruments.process_control import ProcessControl
    from pymobiledevice3.services.dvt.instruments.sysmontap import Sysmontap

    def emit(kind, data):
        print(json.dumps({"kind": kind, "data": data}, default=str), flush=True)

    async with AsyncExitStack() as stack:
        rsd = await stack.enter_async_context(UserspaceRsdTunnel(serial=serial))
        dvt = await stack.enter_async_context(DvtProvider(rsd))
        graphics = await stack.enter_async_context(Graphics(dvt))
        sysmon = await stack.enter_async_context(
            await Sysmontap.create(dvt, interval=interval_ms))
        control = await stack.enter_async_context(ProcessControl(dvt))
        active = {"pid": int(initial_pid or 0)}

        async def graphics_stream():
            first = True
            async for row in graphics:
                if not isinstance(row, dict):
                    continue
                if first:
                    first = False
                    continue
                emit("graphics", row)

        async def sysmon_stream():
            first_system = True
            async for row in sysmon:
                if not isinstance(row, dict):
                    continue
                usage = row.get("SystemCPUUsage")
                if isinstance(usage, dict):
                    if first_system:
                        first_system = False
                    else:
                        emit("system", {"cpu_total_load": usage.get("CPU_TotalLoad"),
                                        "enabled_cpus": row.get("EnabledCPUs")})
                processes = row.get("Processes")
                if not isinstance(processes, dict) or not active["pid"]:
                    continue
                for pid, values in processes.items():
                    if int(pid) != active["pid"]:
                        continue
                    entry = dataclasses.asdict(sysmon.process_attributes_cls(*values))
                    emit("process", {"pid": active["pid"],
                                     "cpuUsage": entry.get("cpuUsage"),
                                     "physFootprint": entry.get("physFootprint")})
                    break

        async def pid_stream():
            while True:
                try:
                    active["pid"] = int(await control.process_identifier_for_bundle_identifier(
                        bundle_id) or 0)
                except Exception:
                    active["pid"] = 0
                await asyncio.sleep(2)

        async def network_stream():
            while True:
                pid = active["pid"]
                if not pid:
                    await asyncio.sleep(1)
                    continue
                try:
                    async with NetworkStatistics(dvt, [pid],
                                                 interval_ms=interval_ms) as network:
                        async for sample in network:
                            if active["pid"] != pid:
                                break
                            for record in sample.values():
                                emit("network", record)
                except Exception as exc:
                    print("network stream: %s" % exc, file=sys.stderr, flush=True)
                    await asyncio.sleep(2)

        await asyncio.gather(graphics_stream(), sysmon_stream(), pid_stream(),
                             network_stream())


if __name__ == "__main__":
    if os.environ.get("MOBILEPERFMONITOR_IOS_TRANSPORT") == "mobdev2":
        # CoreDeviceProxy accepts a connection over Wi-Fi lockdown but closes
        # when tunnel establishment starts. Use the paired RemotePairing Wi-Fi
        # service for the developer tunnel instead.
        from pymobiledevice3.exceptions import UserspaceTunnelUnavailableError
        from pymobiledevice3.remote import userspace_tunnel
        from pymobiledevice3.remote import tunnel_service

        async def wifi_tunnel_provider(serial=None, autopair=True,
                                       remotepairing_fallback=True):
            if os.environ.get("MOBILEPERFMONITOR_IOS_DEBUG"):
                print("RemotePairing tunnel search: %r" % serial, file=sys.stderr,
                      flush=True)
            services = await tunnel_service.get_remote_pairing_tunnel_services(
                udid=serial, bonjour_timeout=6)
            if not services:
                raise UserspaceTunnelUnavailableError(
                    "iPhone 未广播无线开发者配对服务；请通过 USB 连接一次以建立 RemotePairing 配对")
            return services[0], None

        userspace_tunnel._create_no_root_tunnel_provider = wifi_tunnel_provider

    if len(sys.argv) >= 2 and sys.argv[1] == "monitor-all":
        import argparse
        import asyncio

        parser = argparse.ArgumentParser(prog="MobilePerfMonitorIOS monitor-all")
        parser.add_argument("--udid", required=True)
        parser.add_argument("--bundle-id", required=True)
        parser.add_argument("--pid", default="0")
        parser.add_argument("--interval", type=int, default=1000)
        options = parser.parse_args(sys.argv[2:])
        asyncio.run(monitor_all(options.udid, options.bundle_id, options.pid,
                                options.interval))
        sys.exit(0)

    if sys.argv[1:5] == ["developer", "dvt", "sysmon", "monitor-system"]:
        import typer
        from pymobiledevice3.cli.cli_common import ServiceProviderDep, async_command
        from pymobiledevice3.cli.developer.dvt import sysmon as sysmon_cli
        from pymobiledevice3.services.dvt.instruments.dvt_provider import DvtProvider
        from pymobiledevice3.services.dvt.instruments.sysmontap import Sysmontap

        @sysmon_cli.cli.command("monitor-system")
        @async_command
        async def monitor_system(service_provider: ServiceProviderDep,
                                 interval: int = typer.Option(1000, "--interval")) -> None:
            first_usage = True
            async with DvtProvider(service_provider) as dvt:
                async with await Sysmontap.create(dvt, interval=interval) as sysmon:
                    async for row in sysmon:
                        if not isinstance(row, dict):
                            continue
                        usage = row.get("SystemCPUUsage")
                        if not isinstance(usage, dict):
                            continue
                        if first_usage:
                            first_usage = False
                            continue
                        print(json.dumps({"cpu_total_load": usage.get("CPU_TotalLoad"),
                                          "enabled_cpus": row.get("EnabledCPUs")}),
                              flush=True)

    # The upstream sysmon CLI pretty-prints to stdout. The desktop collector
    # consumes one complete, promptly flushed JSON sample per line instead.
    if sys.argv[1:7] == ["developer", "dvt", "sysmon", "process",
                          "monitor", "process"]:
        from pymobiledevice3.cli.developer.dvt.sysmon import process

        process.print_json = lambda value: print(json.dumps(value, default=str),
                                                  flush=True)
        # The first snapshot already has physFootprint. cpuUsage may be null,
        # but the desktop collector can show memory without waiting for it.
        process._should_skip_first_snapshot = lambda keys: False
    sys.exit(main())
