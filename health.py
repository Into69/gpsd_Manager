"""One verdict on the whole chain: receiver, converter, gpsd, position and time."""

from storage import config_dir, debug_file

LINE_MAX_AGE_S = 5.0  # a set arrives every second
FIX_MAX_AGE_S = 5.0


def summarise(converter: dict, gps: dict, gpsd_state: str | None, line_age_s: float | None,
              servers: list[dict] | tuple = ()) -> dict:
    """The checks, and one sentence about the first thing that is wrong and what to do.

    converter: MCODEConverterManager.get_status(), gps: GpsdStream.snapshot(),
    gpsd_state: as systemd says, None where gpsd is not managed (Windows),
    servers: RemoteWatch.states(). A check that does not apply is None.
    """
    mode = converter["wanted"]  # "serial", "manual" or None for a receiver that gpsd reads itself
    parsed, gps_time = gps.get("receiver") or {}, gps["gps_time"]
    fix_age = gps.get("fix_age_s")
    gpsd_fix = bool(gps["connected"] and fix_age is not None and fix_age <= FIX_MAX_AGE_S)
    gpsd_data = bool(gps["connected"] and gps["data_age_s"] is not None and gps["data_age_s"] <= FIX_MAX_AGE_S)

    connected = converter["state"] == "receiving" if mode == "serial" else None if mode else gpsd_data
    managed = gpsd_state is not None
    fix = bool(parsed.get("has_fix")) if mode == "serial" else True if mode else gpsd_fix
    checks = {
        "converter_running": converter["running"] if mode else None,
        "receiver_connected": connected,
        "last_line_age_s": round(line_age_s, 1) if mode == "serial" and line_age_s is not None else None,
        "fix": fix,
        "time_trusted": bool(gps_time["trusted"]) if mode == "serial" else None,
        "gpsd_running": gpsd_state == "active" if managed else None,
        "gpsd_receiving": gpsd_fix if managed else None,
    }
    status, message = _verdict(mode, converter, checks, gps_time, line_age_s, servers)
    return {"status": status, "message": message, "mode": mode, **checks}


def _verdict(mode, converter, checks, gps_time, line_age_s, servers) -> tuple[str, str]:
    """ "ok", "warning" (usable with a limit) or "error" (no position or time), and the sentence."""
    if mode and not converter["running"]:
        reason = f" ({converter['errors'][-1]})" if converter["errors"] else ""
        return "error", f"The converter is not running and is being started again{reason}."
    if mode == "serial" and not checks["receiver_connected"]:
        if converter["state"] == "starting":
            return "warning", "The converter is starting. Wait a few seconds."
        if "ermission" in (converter["detail"] or ""):
            return "error", "gpsd Manager may not open the serial port. Add its user to the group dialout and restart it."
        if converter["state"] == "unrecognised":
            return "error", "The receiver sends data that is not recognised. Check the baud rate and data format, or click Find receivers."
        return "error", "The receiver does not answer. Check its cable and power, and the chosen port."
    if mode == "serial" and (line_age_s is None or line_age_s > LINE_MAX_AGE_S):
        return "error", "The receiver has stopped sending. Unplug it and plug it in again."
    if mode is None and not checks["receiver_connected"]:
        for server in servers:
            name = server["source"].removeprefix("gpsd://")
            if server["state"] == "unreachable":
                return "error", (f"The gpsd server {name} cannot be reached ({server['error']}). Check that it is on, listens on "
                                 "the network (gpsd option -G) and is not blocked by a firewall. gpsd connects again by itself.")
            if server["state"] == "silent":
                return "error", f"The gpsd server {name} answers but has no data. Check the receiver there."
            if server["state"] == "connecting" and checks["gpsd_running"] is not False:
                return "warning", f"gpsd is being connected to the gpsd server {name} again. This can take a minute."
    if checks["gpsd_running"] is False:
        return "error", "gpsd is not running. Click Start on the page gpsd."
    if mode is None and not checks["receiver_connected"]:
        return "error", "gpsd gets no data. Choose a receiver on the page Receiver or gpsd."
    if not checks["fix"]:
        return "error", "The receiver has no position yet. Give its antenna a clear view of the sky and wait a few minutes."
    if mode == "serial" and gps_time["utc"] is None:  # gpsd reports nothing without it
        return "error", "The receiver gives a position but no time. Wait a few minutes."
    if checks["gpsd_receiving"] is False:
        if converter["running"] and not converter["device_in_config"]:
            return "error", "gpsd does not read from the converter. Click Add to gpsd on the page Receiver."
        return "error", "gpsd does not pass on the position yet. If this lasts over a minute, click Restart on the page gpsd."
    if converter.get("save_error"):
        return "warning", f"It works, but will not after a restart: settings cannot be saved in {config_dir()}. Check its permissions and free space."
    if mode == "manual":
        return "warning", "A position entered by hand is in use, and the time is not from GPS. Clear it to use the receiver."
    if mode == "serial" and not gps_time["trusted"]:
        return "warning", "The time of day is right, but the date may be off by whole weeks. Connect to a network once to settle it."
    if converter.get("file_error"):
        return "warning", f"It works, but other programs cannot read {debug_file()}. Delete that file: it probably belongs to another user."
    return "ok", "Everything works."
