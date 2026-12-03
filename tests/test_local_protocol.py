"""Check the local stove frame translation against a real captured reply."""

from custom_components.maestro_mcz.maestro.local.protocol import (
    encode_command,
    parse_frame,
    to_cloud_json,
    to_counters_json,
)

# Captured from a real M1 stove (switched off, 22.5 °C room, 24 °C set point).
REAL_FRAME = (
    "01|00|06|06|00|001e|2d|ff|00|ff|00|0096|0000|0000|0000|00|00|ff|00|29|01|0066"
    "|01|00|00|00|30|46|46|0f|010a09|0f|13|00|1e|0b|07ea|009aba06|005c01d0|00018bf3"
    "|0001a609|000313c9|0012a5e7|0000|0000|02e6|0000|00|00|01|00|00|ff|ff|ff|ff|40"
    "|32|ff|ff|01"
)
# C|RecuperoParametriExtra from the same stove: standby delay 300 s, eco hysteresis 2/0.
REAL_EXTRA = "03|02|03|01|012c|02|00|ff|ff|ff|ff|ff|ff|01|01|00|00|00|00|00|00|ff|ff|00"


def test_settings_frame_gives_standby_delay_and_hysteresis() -> None:
    """The Start/Stop settings must match what the Cloud reported for this stove."""
    status, _ = to_cloud_json(parse_frame(REAL_FRAME), parse_frame(REAL_EXTRA, "03|"))

    assert status["rit_ing_standby"] == 300
    assert status["ist_eco_neg_amb"] == 2
    assert status["ist_eco_pos_amb"] == 0


def test_settings_use_the_technical_write_command() -> None:
    """These settings were captured as WriteTecniciParametri with a byte count.

    The stove expects the value as fixed-width hex; anything that would not fit
    must go to the Cloud rather than be cut off.
    """
    # 1. Standby delay 360 s: parameter 148, two bytes.
    assert (
        encode_command("m1_rit_ing_standby", 360, None)
        == "C|WriteTecniciParametri|148|2|0168"
    )
    # 2. Eco hysteresis 3: parameter 294, one byte.
    assert (
        encode_command("m1_ist_eco_neg_amb", 3.0, None)
        == "C|WriteTecniciParametri|294|1|03"
    )
    # 3. A value too large for two bytes is not sent locally.
    assert encode_command("m1_rit_ing_standby", 70000, None) is None
    # 4. The comfort recipe was captured as a normal parameter write.
    assert encode_command("m1_mod_lav_att", 13, None) == "C|WriteParametri|149|13"


def test_real_frame_gives_the_readings_the_stove_display_showed() -> None:
    """A switched-off stove must show off, its room temperature and set point.

    These are the values the existing gateway decoded from the same reply, so the
    local connection shows the same numbers people already trust.
    """
    fields = parse_frame(REAL_FRAME)
    status, state = to_cloud_json(fields)

    assert fields[45] == 742  # ignitions, proves the index alignment
    assert status["stato_stufa"] == 0
    assert state["state"] == "Stufa spenta"
    assert state["temp_amb_install"] == 22.5
    assert status["set_amb1"] == 24.0
    assert state["temp_fumi"] == 30
    assert state["temp_scheda"] == 35.0
    assert status["IsInError"] is False


def test_real_frame_matches_the_cloud_wording_for_the_same_stove() -> None:
    """Values must look exactly like the Cloud's, or entities would misread them.

    The Cloud reports fan level 6 as "auto" and firmware as dotted text; the
    expected values come from this stove's own Cloud diagnostics.
    """
    # 1. Read the captured local reply.
    status, _ = to_cloud_json(parse_frame(REAL_FRAME))

    # 2. Fans on automatic and firmware use the Cloud's wording.
    assert status["set_vent_v1"] == "auto"
    assert status["set_vent_v3"] == 0
    assert status["sm_vs_app"] == "1.10.9"
    assert status["nome_banca_dati_sel"] == 15
    assert status["toni_buzz"] == 1
    assert status["mod_lav_att"] == "dynamic"


def test_mode_follows_field_22() -> None:
    """Switching to manual on the real stove cleared field 22; auto sets it."""
    fields = parse_frame(REAL_FRAME)
    fields[22] = 0

    status, state = to_cloud_json(fields)

    assert status["mod_lav_att"] == "manual"
    assert state["mod_lav_att"] == "manual"
    assert encode_command("m1_automode", True, None) == "C|WriteParametri|40|1"
    assert encode_command("m1_automode", False, None) == "C|WriteParametri|40|0"


def test_alarm_state_uses_the_cloud_alarm_wording() -> None:
    """An ignition failure must reach Home Assistant as alarm A01, like the Cloud."""
    fields = parse_frame(REAL_FRAME)
    fields[1] = 50
    status, state = to_cloud_json(fields)

    assert state["state"].startswith("A01 - ")  # type: ignore[union-attr]
    assert status["IsInError"] is True


def test_commands_use_the_stove_parameter_numbers() -> None:
    """Common controls go straight to the stove; temperatures use half degrees."""
    fields = parse_frame(REAL_FRAME)

    assert encode_command("m1_set_amb1", 21.5, fields) == "C|WriteParametri|42|43"
    assert encode_command("set_vent_v1", 3, fields) == "C|WriteParametri|37|3"
    assert encode_command("m1_att_eco", True, fields) == "C|WriteParametri|41|1"


def test_alarm_reset_uses_the_value_the_cloud_sends() -> None:
    """The Cloud resets alarms with value 255; locally that is parameter 1."""
    assert encode_command("m1_com_reset_allarm", 255, None) == "C|WriteParametri|1|255"


def test_power_toggle_follows_the_current_stove_state() -> None:
    """A power toggle on a switched-off stove must switch it on, never off."""
    fields = parse_frame(REAL_FRAME)
    assert encode_command("m1_stato_stufa", True, fields) == "C|WriteParametri|34|1"

    fields[1] = 13  # heating at power 3
    assert encode_command("m1_stato_stufa", True, fields) == "C|WriteParametri|34|40"
    assert encode_command("m1_stato_stufa", True, None) is None


def test_unknown_commands_stay_with_the_cloud() -> None:
    """Controls without a known local number must not be guessed locally."""
    assert encode_command("m1_temp_comfort", 21, None) is None
    assert encode_command("com_on_off", 7, None) is None
    # A word the stove cannot take as a number goes to the Cloud instead of failing.
    assert encode_command("m1_set_vent_v1", "turbo", None) is None


def test_counters_come_from_the_info_frame() -> None:
    """Ignitions and operating times must match the Cloud's statistics.

    The captured frame is two days older than the Cloud reading of 744
    ignitions, so 742 here is the expected value.
    """
    counters = to_counters_json(parse_frame(REAL_FRAME))

    assert counters["num_acc"] == 742
    assert counters["cont_tot_t_lavoro"] == 10140166  # seconds
    assert counters["cont_tot_t_lav1"] == 0x5C01D0
    assert counters["ore_prox_manut"] == 0


def test_manual_power_is_read_only_while_the_stove_is_off() -> None:
    """Field 29 shows the manual power setting only when the stove is off.

    While heating it shows the live level, which in auto mode differs from the
    setting; then the value must not be reported as the manual setting.
    """
    # 1. Stove off, field 29 = 10 + 3: manual power 3.
    fields = parse_frame(REAL_FRAME)
    fields[29] = 13
    status_off, _ = to_cloud_json(fields)

    # 2. Stove heating at power 5.
    fields[1] = 15
    fields[29] = 15
    status_heating, _ = to_cloud_json(fields)

    assert status_off["set_pot_man"] == 3
    assert "set_pot_man" not in status_heating
