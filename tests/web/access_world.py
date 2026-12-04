"""A small world of owners, a shared viewer and an administrator, for the access tests.

Profiles: 1 "Alicia" (owner alice, shared with vera, watch 1, a destination),
2 "Kidos" (owner alice, not shared, watch 2), 3 "Bobby" (owner bob, watch 3),
4 "Orphan" (no owner, watch 4). Administrator: ``root`` (group ``admins``).
"""

from __future__ import annotations

import dataclasses
import shutil
from datetime import datetime
from pathlib import Path

from sqlalchemy import select
from web_helpers import WebEnv, forward_env, make_offer

from tor_finder.contracts import City
from tor_finder.core.models import Finding
from tor_finder.core.service import WatchData

PROFILES = {1: ("Alicia", "alice"), 2: ("Kidos", "alice"), 3: ("Bobby", "bob"), 4: ("Orphan", None)}
DOCTORS = {1: "Dr One", 2: "Dr Two", 3: "Dr Three", 4: "Dr Four"}
ROLES = {
    "unrelated": ("bob", ""),
    "viewer": ("vera", ""),
    "owner": ("alice", ""),
    "admin": ("root", "admins"),
}


def build_world(path: Path) -> Path:
    """Create the seeded database file ``path/world.db`` and return it."""
    env = WebEnv(path)
    for pid, (name, owner) in PROFILES.items():
        profile = env.service.create_profile(name, owner=owner)
        assert profile.id == pid
        env.service.create_watch(
            WatchData(
                profile_id=pid,
                specialty_code="S1",
                specialty_name="עיניים",
                cities=[City(str(pid), f"City{pid}")],
            )
        )
        offer = dataclasses.replace(
            make_offer(url=f"https://example.test/book/{pid}", doctor_id=f"d{pid}"),
            doctor_name=DOCTORS[pid],
            city_code=str(pid),
            slots=(datetime(2026, 12, 1, 9, 5), datetime(2026, 12, 2, 11, 0)),
        )
        env.provider.results[str(pid)] = [offer]
    env.service.create_channel(1, "email", "alice@mail.test")
    env.service.add_share(1, "vera")
    for pid in PROFILES:
        env.client.post(f"/watches/{pid}/run")
    with env.sf() as session:  # hybrid-style extra slots on the shared profile's finding
        first = session.scalars(select(Finding).where(Finding.doctor_name == DOCTORS[1])).one()
        first.extra_slots = ["2026-12-02T11:00:00", "2026-12-03T08:30:00"]
        session.commit()
    return path / "t.db"


def open_as(tmp_path: Path, template: Path, role: str, **kwargs) -> WebEnv:
    """A fresh forward-mode app on a copy of the world, with the client logged in as ``role``."""
    shutil.copy(template, tmp_path / "t.db")
    env = forward_env(tmp_path, **kwargs)
    user, groups = ROLES[role]
    env.as_user(user, groups)
    return env
