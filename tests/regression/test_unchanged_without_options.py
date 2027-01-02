"""Every 1.2.0 feature is opt-in: without new options the add-on behaves exactly like 1.1.1."""

import json
from pathlib import Path

from tests.regression.scenario import record

BASELINE = Path(__file__).with_name("baseline_1_1_1.json")


async def test_discovery_topics_and_telegrams_equal_1_1_1(tmp_path):
    log = json.loads(json.dumps(await record(workdir=tmp_path)))
    baseline = json.loads(BASELINE.read_text())
    for step, (now, before) in enumerate(zip(log, baseline, strict=False)):
        assert now == before, f"step {step} differs"
    assert len(log) == len(baseline)
