"""Translate the stove's local RecuperoInfo frame and WriteParametri commands.

Frame layout and command IDs follow github.com/Chibald/maestrogateway. The
frame is turned into the same JSON keys the Cloud returns for M1 stoves, so the
upstream entities keep working unchanged.
"""

from __future__ import annotations

GET_INFO = "C|RecuperoInfo"
INFO_PREFIX = "01|"
GET_EXTRA = "C|RecuperoParametriExtra"
EXTRA_PREFIX = "03|"
_UNUSED = 0xFF

# Stove_State (frame index 1) -> Italian Cloud state text known to CURRENT_STATE_ALIASES.
_STATE_TEXT = {
    0: "Stufa spenta",
    2: "Clean a freddo",
    3: "Load a freddo",
    4: "Start 1 a freddo",
    5: "Start 2 a freddo",
    6: "Clean a caldo",
    7: "Load a caldo",
    8: "Start 1 a caldo",
    9: "Start 2 a caldo",
    10: "Stabilizzazione",
    11: "Potenza 1",
    12: "Potenza 2",
    13: "Potenza 3",
    14: "Potenza 4",
    15: "Potenza 5",
    40: "Spegnimento",
    41: "Raffreddamento",
    42: "Pulizia Low",  # wording the Cloud reported for this stove on 2026-12-02
    43: "Pulizia high",
    46: "Standby",
    69: "Attesa allarme sicurezze",
}
_ALARMS = {
    50: "A01", 51: "A02", 52: "A03", 53: "A04", 54: "A05", 55: "A06",
    56: "A09", 57: "A11", 58: "A13", 59: "A14", 60: "A18", 61: "A19",
    62: "A20", 63: "A21", 64: "A22", 65: "A23", 66: "A12", 67: "A17",
}  # fmt: skip
_FAN_AUTO = 6  # the Cloud reports fan level 6 as "auto"

# Stove states that mean "running" for the on/off toggle.
_OFF_STATES = frozenset({0, 40, 41, 46}) | frozenset(_ALARMS) | {69}


def parse_frame(frame: str, prefix: str = INFO_PREFIX) -> list[int]:
    """Return the hex fields of a stove reply as integers (index 0 = type)."""
    if not frame.startswith(prefix):
        raise ValueError(f"Expected a {prefix!r} frame: {frame[:10]!r}")
    return [int(part, 16) for part in frame.split("|")]


def _temp(raw: int) -> float | None:
    return None if raw == _UNUSED else raw / 2


def _fan(raw: int) -> int | str:
    return "auto" if raw == _FAN_AUTO else raw


def to_cloud_json(
    fields: list[int], extra: list[int] | None = None
) -> tuple[dict[str, object], dict[str, object]]:
    """Build (Status, State) JSON in Cloud key names from parsed frame fields.

    `extra` is the C|RecuperoParametriExtra reply; its fields 4-6 were matched
    by changing each setting through the Cloud on the real stove (2026-12-02).
    """
    state_id = fields[1]
    alarm = _ALARMS.get(state_id)
    common: dict[str, object] = {
        "IsConnected": True,
        "IsInError": alarm is not None,
        "temp_amb_install": _temp(fields[6]),
        "set_amb1": fields[26] / 2,
        "crono_enabled": bool(fields[25]),
        "att_eco": bool(fields[23]),
        # Field 22 switched 1 -> 0 when the mode went auto -> manual (2026-12-02).
        # shortcut: only the two bootloader-1.2 modes; recipe presets (comfort,
        # overnight, turbo; field 18) show as manual/dynamic until verified.
        # State reads this same key into its `mode` attribute.
        "mod_lav_att": "dynamic" if fields[22] else "manual",
    }
    firmware = fields[30]
    status = {
        **common,
        "stato_stufa": state_id,
        "set_vent_v1": _fan(fields[2]),
        "set_vent_v2": _fan(fields[3]),
        "set_vent_v3": _fan(fields[4]),
        "index_vel_v1": fields[2],
        "index_vel_v2": fields[3],
        "index_vel_v3": fields[4],
        "silent_enabled": bool(fields[24]),
        "sens_liv_pellet": fields[47] != 0,
        "act": bool(fields[20]),
        "toni_buzz": fields[49],
        "ore_prox_manut": fields[43],
        "nome_banca_dati_sel": fields[31],
        "sm_vs_app": f"{firmware >> 16}.{firmware >> 8 & 0xFF}.{firmware & 0xFF}",
        "ore": fields[32],
        "minuti": fields[33],
        "giorno": fields[34],
        "mese": fields[35],
        "anno": fields[36],
    }
    # Field 29 is 10 + power level. With the stove off it is the manual setting
    # (1 -> 3 followed it on 2026-12-03); while heating it is the live level,
    # which in auto differs from the setting, so the Cloud fills that case.
    if not is_running(fields) and 11 <= fields[29] <= 15:
        status["set_pot_man"] = fields[29] - 10
    if extra is not None:
        status["rit_ing_standby"] = extra[4]
        status["ist_eco_neg_amb"] = extra[5]
        status["ist_eco_pos_amb"] = extra[6]
    state = {
        **common,
        "state": f"{alarm} - Alarm" if alarm else _STATE_TEXT.get(state_id),
        "temp_fumi": fields[5],
        "temp_scheda": fields[28] / 2,
        "vel_real_ventola_fumi": fields[12],
        "vel_imp_coclea": fields[13],
        "vel_real_coclea": fields[14],
        # shortcut: HYDRO water temperatures (frame 7-9) are left to the Cloud;
        # air stoves report 0 there, which would invent a boiler reading.
    }
    if alarm:
        state["last_alarm"] = alarm
    return status, state


def to_counters_json(fields: list[int]) -> dict[str, object]:
    """Lifetime counters from the info frame, in the Cloud's units (seconds).

    Matched against this stove's Cloud counters: 742 vs 744 ignitions and
    10140166 vs 10168044 s two days apart.
    """
    return {
        "num_acc": fields[45],
        "cont_tot_t_lavoro": fields[37],
        "cont_tot_t_lav1": fields[38],
        "cont_tot_t_lav2": fields[39],
        "cont_tot_t_lav3": fields[40],
        "cont_tot_t_lav4": fields[41],
        "cont_tot_t_lav5": fields[42],
        "ore_prox_manut": fields[43],
    }


def is_running(fields: list[int]) -> bool:
    """Tell whether the stove is heating or starting, for the power toggle."""
    return fields[1] not in _OFF_STATES


# Cloud command name -> (WriteParametri ID, encoding). IDs from maestrogateway,
# or captured from the Cloud's own commands to this stove (2026-12-02, marked).
_COMMANDS: dict[str, tuple[int, str]] = {
    "silent_enabled": (45, "onoff"),
    "automode": (40, "onoff"),  # captured: manual 40|0, auto 40|1
    "mod_lav_att": (149, "int"),  # captured: comfort recipe 149|13
    "toni_buzz": (50, "onoff"),
    "com_reset_allarm": (1, "int"),  # Cloud sends 255
    "reset_active": (2, "int"),  # Cloud sends 255
    "set_amb1": (42, "temperature"),
    "set_vent_v1": (37, "int"),
    "set_vent_v2": (38, "int"),
    "set_vent_v3": (39, "int"),
    "att_eco": (41, "onoff"),
    "potenza_att": (36, "int"),
    "set_pot_man": (36, "int"),
    "crono_enabled": (1111, "onoff"),
    "sens_liv_pellet": (148, "onoff"),
    "stato_stufa": (34, "power"),
    "com_on_off": (34, "power"),
}

# Cloud command name -> (WriteTecniciParametri ID, value bytes), captured from the
# Cloud's commands: standby delay 148|2|0168 (360 s), eco hysteresis 294|1|03.
# A separate numbering from WriteParametri (148 there is the pellet sensor).
_TECHNICAL: dict[str, tuple[int, int]] = {
    "rit_ing_standby": (148, 2),
    "ist_eco_neg_amb": (294, 1),
}


def encode_command(
    sensor_name: str, value: object, fields: list[int] | None
) -> str | None:
    """Return the local command string, or None when the Cloud must handle it.

    `fields` is the last frame; a boolean power command is a toggle and needs it.
    """
    name = sensor_name.removeprefix("m1_")
    if name in _TECHNICAL:
        param, size = _TECHNICAL[name]
        try:
            number = int(_number(value))
        except ValueError:
            return None
        if not 0 <= number < 256**size:
            return None  # would not fit; never send a truncated value
        return f"C|WriteTecniciParametri|{param}|{size}|{number:0{2 * size}X}"
    if name not in _COMMANDS:
        return None
    param, kind = _COMMANDS[name]
    try:
        raw = _encode_value(kind, value, fields)
    except ValueError:
        return None  # a value the stove cannot take as a number: let the Cloud decide
    return None if raw is None else f"C|WriteParametri|{param}|{raw}"


def _encode_value(kind: str, value: object, fields: list[int] | None) -> int | None:
    if kind == "power":
        if value is True:
            if fields is None:
                return None
            raw = 40 if is_running(fields) else 1
        elif value in (1, 40):
            raw = int(_number(value))
        else:
            return None  # unknown Cloud mapping value: let the Cloud decide
    elif kind == "temperature":
        raw = int(_number(value) * 2)
    elif kind == "onoff":
        raw = 1 if value in (True, 1, "1", "on") else 0
    else:
        raw = int(_number(value))
    return raw


def _number(value: object) -> float:
    if isinstance(value, (bool, int, float, str)):
        return float(value)
    raise ValueError(f"Unsupported command value: {value!r}")
