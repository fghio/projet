"""
ProJet test-suite for cigarette (end-burning) grains made of layers of different propellants.

Within a layer everything is constant, so each phase has a closed form (the same one used
in exam exercises): Kn = (D/Dt)², pc = (a ρp c* Kn)^(1/(1-n)), r = a pcⁿ, t = L/r, F = C_F pc At.
The tests re-derive them independently and check the sequence of the phases.

Run from the project root:   python3 -m pytest
"""
import copy
import io
import math
import os
import sys
from contextlib import redirect_stdout

import numpy as np
import pytest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
sys.path.insert(0, ROOT)

from engineCycle import parse_openfoam_style, run_engine
from gui.validation import validate_inputs, diagnose
from src.write.exerciseText import generate_exercise_text, generate_data_section

G0 = 9.80665


def load_preset():
    with open(os.path.join(ROOT, "etc", "inputs", "input_endBurner")) as f:
        return parse_openfoam_style(f.read())


PRESET = load_preset()


def solve(config):
    with redirect_stdout(io.StringIO()), np.errstate(all="ignore"):
        return run_engine(copy.deepcopy(config))


def evaluate(config):
    res, _, issues = diagnose(config, lambda c: (solve(c), ""))
    return res, issues


def variant(**changes):
    """preset with changes given as section__key=value (None removes the key)"""
    cfg = copy.deepcopy(PRESET)
    for path, value in changes.items():
        keys = path.split("__")
        target = cfg
        for k in keys[:-1]:
            target = target.setdefault(k, {})
        if value is None:
            target.pop(keys[-1], None)
        else:
            target[keys[-1]] = value
    return cfg


def close(a, b, rel=1e-9):
    return math.isclose(a, b, rel_tol=rel, abs_tol=1e-12 * max(1.0, abs(b)))


def phase(config, layer):
    """closed-form quasi-steady phase of one layer"""
    common = config.get("hotGasProperties", {})
    g, R = layer.get("gamma", common.get("gamma")), layer.get("R", common.get("R"))
    cp = layer.get("cp", g * R / (g - 1) if ("gamma" in layer or "R" in layer or "cp" not in common) else common["cp"])
    noz = config["components"]["nozzle"]
    D, Dt, eps, eta = config["components"]["grain"]["diameter"], noz["throat_diameter"], noz["area_ratio"], noz.get("efficiency", 1.0)
    pa = config.get("ambientProperties", {}).get("pressure", 0)
    At, Ab = math.pi * Dt ** 2 / 4, math.pi * D ** 2 / 4
    Tc, rho, n = layer["flame_temperature"], layer["density"], layer["burn_rate_exponent"]
    a = layer["burn_rate_coefficient"] * 1e-3 / 1e6 ** n
    c_star = math.sqrt(R * Tc / g) * ((g + 1) / 2) ** ((g + 1) / (2 * (g - 1)))
    pc = (a * rho * c_star * Ab / At) ** (1 / (1 - n))
    r = a * pc ** n
    f = lambda M: 1 / M * (2 / (g + 1) * (1 + (g - 1) / 2 * M * M)) ** ((g + 1) / (2 * (g - 1))) - eps  # noqa: E731
    M = 3.0
    for _ in range(100):
        M -= f(M) / ((f(M + 1e-7) - f(M - 1e-7)) / 2e-7)
    pe = pc * (1 + (g - 1) / 2 * M * M) ** (-g / (g - 1))
    Te = Tc - eta * (Tc - Tc * (pe / pc) ** ((g - 1) / g))
    ue = math.sqrt(2 * cp * (Tc - Te))
    m = pc * At / c_star
    F = m * ue + (pe - pa) * eps * At
    t = layer["length"] / r
    mass = rho * Ab * layer["length"]
    return dict(pc=pc, r=r, t=t, F=F, m=m, c_star=c_star, mass=mass, I=F * t, CF=F / (pc * At), Kn=Ab / At)


def layers(config):
    from src.rocket.grain import layerBlocks
    return [layer for _, layer in layerBlocks(config["components"]["grain"])]


def check(config, res):
    expected = [phase(config, layer) for layer in layers(config)]
    got = res["phases"]
    assert len(got) == len(expected)
    start = 0.0
    for p, e in zip(got, expected):
        for key, ekey in (("pressure", "pc"), ("burn_rate", "r"), ("burn_time", "t"), ("thrust", "F"),
                          ("mass_flow", "m"), ("c_star", "c_star"), ("mass", "mass"), ("CF", "CF")):
            assert close(p[key], e[ekey], rel=1e-7), (p["layer"], key, p[key], e[ekey])
        assert close(p["impulse"], e["I"], rel=1e-7)
        assert close(p["start"], start)
        # mass balance within the layer: ρp r Ab = ṁ
        assert close(layers(config)[p["layer"] - 1]["density"] * p["burn_rate"] * math.pi * config["components"]["grain"]["diameter"] ** 2 / 4,
                     p["mass_flow"], rel=1e-9)
        start += e["t"]
    burn = res["burn"]
    assert close(burn["burn_time"], start)
    assert close(burn["total_impulse"], sum(e["I"] for e in expected), rel=1e-7)
    assert close(res["grain"]["propellant_mass"], sum(e["mass"] for e in expected))
    assert close(burn["burnt_mass"], res["grain"]["propellant_mass"], rel=1e-9)
    assert close(burn["Isp"], burn["total_impulse"] / (res["grain"]["propellant_mass"] * G0))
    assert close(burn["average_pressure"], sum(e["pc"] * e["t"] for e in expected) / start, rel=1e-7)
    assert close(burn["max_pressure"], max(e["pc"] for e in expected), rel=1e-7)
    assert close(res["grain"]["Kn"], expected[0]["Kn"])
    return expected


def test_preset_phases():
    res, issues = evaluate(PRESET)
    assert res is not None, issues
    check(PRESET, res)


def test_preset_is_clean():
    _, issues = evaluate(PRESET)
    assert not [i for i in issues if i["level"] in ("error", "warning")], issues


def test_boost_then_sustain():
    res, _ = evaluate(PRESET)
    boost, sustain = res["phases"]
    assert boost["pressure"] > sustain["pressure"] and boost["thrust"] > sustain["thrust"]
    # the pressure history jumps at the end of the first layer
    h = res["burn"]["history"]
    i = h["layer"].index(2)
    assert close(h["time"][i - 1], h["time"][i]) and h["pressure"][i] < h["pressure"][i - 1]


def test_layer_gas_defaults_to_the_common_one():
    res, _ = evaluate(PRESET)
    assert res["phases"][0]["gamma"] == PRESET["hotGasProperties"]["gamma"]
    assert res["phases"][1]["gamma"] == PRESET["components"]["grain"]["layer2"]["gamma"]


def test_layers_are_read_in_numeric_order():
    cfg = copy.deepcopy(PRESET)
    grain = cfg["components"]["grain"]
    grain["layer10"] = dict(grain["layer2"], length=0.05)
    grain["layer2"], grain["layer1"] = grain.pop("layer2"), grain.pop("layer1")   # file order 10, 2, 1
    res, issues = evaluate(cfg)
    assert res is not None, issues
    assert [p["length"] for p in res["phases"]] == [0.1, 0.4, 0.05]
    check(cfg, res)


def test_single_layer_and_three_layers():
    one = variant(components__grain__layer2=None)
    res, issues = evaluate(one)
    assert res is not None, issues
    check(one, res)
    three = variant(components__grain__layer3=dict(PRESET["components"]["grain"]["layer1"], length=0.05))
    res, issues = evaluate(three)
    assert res is not None, issues
    check(three, res)
    assert res["phases"][2]["pressure"] == pytest.approx(res["phases"][0]["pressure"])   # same propellant as layer 1


def test_vacuum():
    cfg = variant(ambientProperties__pressure=0)
    res, issues = evaluate(cfg)
    assert res is not None, issues
    check(cfg, res)


def test_cp_given_per_layer():
    cfg = variant(components__grain__layer2__cp=1800)
    res, _ = evaluate(cfg)
    check(cfg, res)


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("changes, path", [
    (dict(components__grain__layer1=None, components__grain__layer2=None), ["components", "grain"]),
    (dict(components__grain__layer1__length=0), ["components", "grain", "layer1", "length"]),
    (dict(components__grain__layer2__burn_rate_exponent=1.0), ["components", "grain", "layer2", "burn_rate_exponent"]),
    (dict(components__grain__layer2__density=None), ["components", "grain", "layer2", "density"]),
    (dict(components__grain__layer2__gamma=0.9), ["components", "grain", "layer2", "gamma"]),
    (dict(hotGasProperties__gamma=None), ["components", "grain", "layer1", "gamma"]),
    (dict(components__grain__layer1__colour=3), ["components", "grain", "layer1", "colour"]),
    (dict(components__grain__layerX={"length": 1}), ["components", "grain", "layerX"]),
    (dict(components__grain__diameter=None), ["components", "grain", "diameter"]),
    (dict(components__nozzle__throat_diameter=0.25), ["components", "nozzle", "throat_diameter"]),
    (dict(components__nozzle__area_ratio=None), ["components", "nozzle", "area_ratio"]),
])
def test_validation_flags_wrong_inputs(changes, path):
    issues = validate_inputs(variant(**changes))
    assert any(i["level"] == "error" and i["path"] == path for i in issues), issues


def test_common_gas_not_needed_when_every_layer_has_its_own():
    cfg = variant(hotGasProperties=None, components__grain__layer1__gamma=1.2, components__grain__layer1__R=320)
    res, issues = evaluate(cfg)
    assert res is not None, issues
    check(cfg, res)


def test_unchoked_sustain_is_an_error():
    res, issues = evaluate(variant(components__grain__layer2__burn_rate_coefficient=0.05))
    assert res is None
    assert any(i["level"] == "error" and "choked" in i["message"] for i in issues), issues


def test_sustain_separation_is_warned():
    _, issues = evaluate(variant(components__nozzle__area_ratio=8))
    assert any(i["level"] == "warning" and ("Summerfield" in i["message"] or "shock" in i["message"]) for i in issues), issues


# ---------------------------------------------------------------------------
# Exam text, CLI and API
# ---------------------------------------------------------------------------
def test_exam_text():
    text, data = generate_exercise_text(PRESET), generate_data_section(PRESET)
    assert "sigaretta" in text and "2 strati" in text and "Strato 2" in data
    one = variant(components__grain__layer2=None)
    assert "unico propellente" in generate_exercise_text(one)


def test_cli_prints_every_phase():
    buffer = io.StringIO()
    with redirect_stdout(buffer):
        res = run_engine(copy.deepcopy(PRESET))
    out = buffer.getvalue()
    for p in res["phases"]:
        assert f"Chamber pressure pc      = {p['pressure'] / 1e6:.4f} MPa" in out


flask = pytest.importorskip("flask")


@pytest.fixture(scope="module")
def client():
    from gui.server import app
    return app.test_client()


def test_api(client):
    assert client.get("/api/presets").get_json()["endBurner"] == PRESET
    r = client.post("/api/run", json=PRESET).get_json()
    assert r["ok"], r.get("error")
    st = {s["name"]: s for s in r["results"]["stations"]}
    gas = r["results"]["gases"]["hot"]
    s_exit = gas["cp_s"] * math.log(st["Nozzle exit"]["temperature"] / st["Chamber"]["temperature"]) \
        - gas["R"] * math.log(st["Nozzle exit"]["pressure"] / st["Chamber"]["pressure"])
    assert math.isclose(st["Nozzle exit"]["entropy"], s_exit, rel_tol=1e-9)
    text = client.post("/api/export", json=PRESET).get_json()["text"]
    back = client.post("/api/parse", json={"text": text}).get_json()
    assert back["ok"] and back["config"] == PRESET
    sw = client.post("/api/sweep", json={"config": PRESET, "path": ["components", "grain", "layer1", "length"],
                                         "values": [0.05, 0.1, 0.2]}).get_json()["points"]
    assert [round(p["total_impulse"] / 1000, 6) for p in sw] == sorted(round(p["total_impulse"] / 1000, 6) for p in sw)
