import json, zipfile, pytest
from app.project_config_builder import build_project_settings, embed_project_settings


def _machine():
    return {"name": "Bambu Lab P1S 0.4 nozzle", "extruder_count": 1,
            "bed_size_x": 256, "nozzle_diameter": [0.4], "machine_start_gcode": "START"}


def _process():
    return {"name": "0.20mm Standard", "layer_height": 0.2, "print_speed": 200,
            "compatible_printers": ["Bambu Lab P1S 0.4 nozzle"]}


def _filament():
    return {"name": "Bambu PLA Basic", "filament_type": "PLA",
            "filament_colour": "#FFFFFF", "nozzle_temperature": 220, "bed_temperature": 35}


def test_klipper_machine_gets_extruder_reset_before_layer_change():
    # BIZ-336: Centauri Carbon is klipper with no before_layer_change_gcode; OrcaSlicer 2.4 -51s.
    machine = {**_machine(), "gcode_flavor": "klipper", "layer_change_gcode": "SET_PRINT_STATS_INFO"}
    cfg = build_project_settings(machine, _process(), [_filament()])
    assert "G92 E0" in cfg["before_layer_change_gcode"]


def test_explicit_relative_extrusion_gets_extruder_reset_and_keeps_existing_gcode():
    machine = {**_machine(), "use_relative_e_distances": "1", "before_layer_change_gcode": "; mine\n"}
    gcode = build_project_settings(machine, _process(), [_filament()])["before_layer_change_gcode"]
    assert gcode.startswith("; mine\n") and gcode.count("G92 E0") == 1


def test_extruder_reset_not_duplicated_when_already_present():
    machine = {**_machine(), "gcode_flavor": "klipper", "before_layer_change_gcode": "G92 E0\n; x"}
    assert build_project_settings(machine, _process(), [_filament()])["before_layer_change_gcode"] == "G92 E0\n; x"


def test_absolute_machine_is_left_alone():
    cfg = build_project_settings({**_machine(), "gcode_flavor": "marlin2"}, _process(), [_filament()])
    assert "before_layer_change_gcode" not in cfg


def test_build_sets_from_user():
    assert build_project_settings(_machine(), _process(), [_filament()])["from"] == "user"


def test_process_overrides_machine():
    machine = {**_machine(), "layer_height": 0.3}
    cfg = build_project_settings(machine, _process(), [_filament()])
    assert cfg["layer_height"] == 0.2


def test_filament_fields_become_arrays():
    cfg = build_project_settings(_machine(), _process(), [_filament(), _filament()])
    assert isinstance(cfg["filament_type"], list)
    assert cfg["filament_type"] == ["PLA", "PLA"]


def test_single_filament_produces_length_one_array():
    assert build_project_settings(_machine(), _process(), [_filament()])["filament_type"] == ["PLA"]


def test_metadata_keys_stripped():
    cfg = build_project_settings(_machine(), _process(), [_filament()])
    assert "inherits" not in cfg
    assert "compatible_printers" not in cfg


def test_embed_project_settings_creates_valid_zip(tmp_path):
    src = tmp_path / "src.3mf"
    with zipfile.ZipFile(str(src), "w") as zf:
        zf.writestr("3D/3dmodel.model", "<model/>")
    out = tmp_path / "out.3mf"
    embed_project_settings(str(src), {"from": "user", "layer_height": 0.2}, str(out))
    with zipfile.ZipFile(str(out)) as zf:
        assert "Metadata/project_settings.config" in zf.namelist()
        data = json.loads(zf.read("Metadata/project_settings.config"))
        assert data["layer_height"] == 0.2


def test_embed_preserves_model_settings(tmp_path):
    src = tmp_path / "src.3mf"
    with zipfile.ZipFile(str(src), "w") as zf:
        zf.writestr("3D/3dmodel.model", "<model/>")
        zf.writestr("Metadata/model_settings.config", json.dumps({"objects": []}))
    out = tmp_path / "out.3mf"
    embed_project_settings(str(src), {"from": "user"}, str(out))
    with zipfile.ZipFile(str(out)) as zf:
        assert "Metadata/model_settings.config" in zf.namelist()


def test_empty_filaments_raises():
    with pytest.raises(ValueError, match="filament"):
        build_project_settings(_machine(), _process(), [])


def test_filament_key_omitted_when_no_filament_defines_it():
    """A filament setting no filament in the batch defines (e.g. filament_density)
    must be absent from the config, not written as [""] (regression: previously
    seeded from a fixed 'known keys' set regardless of what filaments actually had)."""
    cfg = build_project_settings(_machine(), _process(), [_filament()])
    assert "filament_density" not in cfg
    assert "filament_vendor" not in cfg


def test_filament_key_present_when_at_least_one_filament_defines_it():
    fil_with_density = {**_filament(), "filament_density": 1.24}
    cfg = build_project_settings(_machine(), _process(), [_filament(), fil_with_density])
    assert cfg["filament_density"] == ["", 1.24]


def test_preset_metadata_never_sent_as_lists():
    """OrcaSlicer reads name/type/setting_id/... as strings; a list makes it throw, drop the
    whole project config, and slice on built-in defaults (seen with Orca 2.4.2)."""
    fil = {**_filament(), "type": "filament", "setting_id": "GFSA00", "filament_id": "GFA00",
           "description": "d", "base_id": "x"}
    proc = {**_process(), "type": "process", "setting_id": "GP004"}
    cfg = build_project_settings({**_machine(), "type": "machine"}, proc, [fil, fil])
    for key in ("type", "setting_id", "filament_id", "description", "base_id"):
        assert key not in cfg
    assert cfg["name"] == "project_settings"
    assert cfg["print_settings_id"] == "0.20mm Standard"
    assert cfg["printer_settings_id"] == "Bambu Lab P1S 0.4 nozzle"
    assert cfg["filament_settings_id"] == ["Bambu PLA Basic", "Bambu PLA Basic"]
    assert cfg["filament_ids"] == ["GFA00", "GFA00"]
    meta = {"version", "name", "from"}
    assert all(isinstance(cfg[k], str) for k in meta)


def test_filament_version_not_sent_as_list():
    """A filament's "version" became ["2.4.0.0"] in the per-filament merge; Orca stopped
    reading at it, dropping every later key (wall_loops stayed at Orca's default 2)."""
    fil = {**_filament(), "version": "2.4.0.0"}
    proc = {**_process(), "version": "2.3.0.0", "wall_loops": "5"}
    cfg = build_project_settings(_machine(), proc, [fil, fil])
    assert cfg["version"] == "2.3.0.0"
    assert cfg["wall_loops"] == "5"
    assert not any(isinstance(cfg.get(k), list) for k in (
        "version", "name", "type", "from", "url", "setting_id", "filament_id",
        "description", "instantiation", "inherits", "renamed_from"))


def test_preset_own_settings_id_kept():
    proc = {**_process(), "print_settings_id": "Cloud Name"}
    assert build_project_settings(_machine(), proc, [_filament()])["print_settings_id"] == "Cloud Name"
