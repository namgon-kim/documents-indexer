import pytest

from tests.support.contract_suite import implementations
from tests.support.faults import FakeClock, FaultPlan, InjectedFault


def test_fault_plan_fails_named_point_the_requested_number_of_times():
    plan = FaultPlan().fail("after_commit", times=2)
    for _ in range(2):
        with pytest.raises(InjectedFault):
            plan.check("after_commit")
    plan.check("after_commit")
    plan.check("before_write")
    assert plan.hits == ["after_commit"] * 3 + ["before_write"]


def test_fake_clock_advances_deterministically():
    clock = FakeClock()
    start = clock.now()
    assert (clock.advance(seconds=30) - start).total_seconds() == 30


store = implementations(memory=lambda request: {"kind": "memory"}, skipped=lambda request: pytest.skip("not configured"))


def test_contract_suite_runs_each_implementation(store):
    assert store["kind"] == "memory"
