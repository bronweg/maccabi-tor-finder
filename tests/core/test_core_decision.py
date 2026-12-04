from datetime import date, datetime

from core_helpers import offer

from tor_finder.contracts import VisitType
from tor_finder.core.decision import (
    DoctorSnapshot,
    decide,
    employee_number,
    filter_offers_by_doctors,
)

KEY = ("d1", "clinic")


def run(offers, states=None, *, visit_type="any", nlt=None, cities=("A", "B")):
    return decide(
        offers, states or {}, visit_type=visit_type, not_later_than=nlt, city_order=list(cities)
    )


def dt(day, hour=10):
    return datetime(2026, 12, day, hour, 0)


def test_first_sighting_notifies():
    r = run([offer(slot=dt(5))])
    assert [f.slot for f in r.new_findings] == [dt(5)]
    assert r.updated_states[KEY] == DoctorSnapshot(dt(5), dt(5))


def test_repeat_does_not_renotify():
    states = {KEY: DoctorSnapshot(dt(5), dt(5))}
    r = run([offer(slot=dt(5))], states)
    assert r.new_findings == ()
    assert r.updated_states[KEY] == DoctorSnapshot(dt(5), dt(5))


def test_earlier_slot_renotifies():
    states = {KEY: DoctorSnapshot(dt(5), dt(5))}
    r = run([offer(slot=dt(3))], states)
    assert [f.slot for f in r.new_findings] == [dt(3)]
    assert r.updated_states[KEY].notified == dt(3)


def test_later_slot_clears_notified():
    states = {KEY: DoctorSnapshot(dt(5), dt(5))}
    r = run([offer(slot=dt(9))], states, nlt=date(2026, 12, 7))
    # later than notified and beyond the threshold: nothing notified, value cleared
    assert r.new_findings == ()
    assert r.updated_states[KEY] == DoctorSnapshot(dt(9), None)


def test_later_slot_within_threshold_counts_as_new():
    states = {KEY: DoctorSnapshot(dt(5), dt(5))}
    r = run([offer(slot=dt(9))], states)
    assert [f.slot for f in r.new_findings] == [dt(9)]
    assert r.updated_states[KEY].notified == dt(9)


def test_disappearance_then_reappearance():
    states = {KEY: DoctorSnapshot(dt(5), dt(5))}
    gone = run([], states)
    assert gone.new_findings == ()
    assert gone.updated_states[KEY] == DoctorSnapshot(None, None)
    back = run([offer(slot=dt(8))], {KEY: gone.updated_states[KEY]})
    assert [f.slot for f in back.new_findings] == [dt(8)]


def test_threshold_filter_is_inclusive_on_date():
    nlt = date(2026, 12, 5)
    assert run([offer(slot=dt(5, 23))], nlt=nlt).new_findings
    r = run([offer(slot=dt(6, 0))], nlt=nlt)
    assert r.new_findings == ()
    assert r.updated_states[KEY] == DoctorSnapshot(dt(6, 0), None)


def test_no_limit_when_threshold_is_none():
    assert run([offer(slot=datetime(2030, 1, 1))], nlt=None).new_findings


def test_visit_type_filter():
    clinic = offer("d1", dt(5), visit_type=VisitType.CLINIC)
    remote = offer("d2", dt(5), visit_type=VisitType.REMOTE)
    only_remote = run([clinic, remote], visit_type="remote")
    assert [f.offer.doctor_id for f in only_remote.new_findings] == ["d2"]
    only_clinic = run([clinic, remote], visit_type="clinic")
    assert [f.offer.doctor_id for f in only_clinic.new_findings] == ["d1"]
    both = run([clinic, remote], visit_type="any")
    assert len(both.new_findings) == 2


def test_any_tracks_visit_types_separately():
    r = run(
        [
            offer("d1", dt(5), visit_type=VisitType.CLINIC),
            offer("d1", dt(6), visit_type=VisitType.REMOTE),
        ]
    )
    assert set(r.updated_states) == {("d1", "clinic"), ("d1", "remote")}


def test_only_earliest_slot_matters():
    o = offer(slot=dt(5))
    o = type(o)(**{**o.__dict__, "slots": (dt(5), dt(6), dt(7))})
    r = run([o])
    assert [f.slot for f in r.new_findings] == [dt(5)]


def test_sorted_by_slot_then_city_priority():
    offers = [
        offer("d1", dt(5, 12), city_code="A"),
        offer("d2", dt(5, 9), city_code="B"),
        offer("d3", dt(5, 9), city_code="A"),
        offer("d4", dt(4, 15), city_code="B"),
    ]
    r = run(offers, cities=("A", "B"))
    assert [f.offer.doctor_id for f in r.new_findings] == ["d4", "d3", "d2", "d1"]
    r = run(offers, cities=("B", "A"))
    assert [f.offer.doctor_id for f in r.new_findings] == ["d4", "d2", "d3", "d1"]


# ---- doctor filter -------------------------------------------------------------------------


def test_employee_number_prefers_refs_then_the_part_of_doctor_id_before_the_dash():
    assert employee_number(offer("900-61", employee_id="777")) == "777"
    assert employee_number(offer("900-61")) == "900"
    assert employee_number(offer("900-61-7")) == "900"
    assert employee_number(offer("900")) == "900"


def test_filter_keeps_every_clinic_of_the_chosen_doctor_and_nothing_else():
    a1, a2 = offer("900-1", city_code="A"), offer("900-2", city_code="B")
    b = offer("901-1")
    c = offer("x-9", employee_id="902")
    assert filter_offers_by_doctors([a1, b, a2, c], ["900"]) == [a1, a2]
    assert filter_offers_by_doctors([a1, b, a2, c], ["902", "901"]) == [b, c]
    assert filter_offers_by_doctors([a1, b], ["999"]) == []


def test_filter_with_no_doctors_keeps_everything_in_order():
    offers = [offer("900-1"), offer("901-1")]
    assert filter_offers_by_doctors(offers, []) == offers
    assert filter_offers_by_doctors(iter(offers), ()) == offers
