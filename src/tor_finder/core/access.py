"""Who may see and change what.

``Access`` wraps the ``Service`` for one viewer (a ``Principal``). The web routes call this layer
for everything that belongs to a profile, so a missing check in a route or a template cannot leak
data: an object the viewer may not know about raises ``NotFoundError`` (a 404), never a 403.

Roles per profile:
  * ``manage``: the owner, and administrators (all profiles): full control.
  * ``view``: a user the profile is shared with: its watches and findings, read-only.
  * nothing: the profile does not exist for this viewer.

A profile without an owner is visible to administrators only. When authentication is off
(``Principal.enforced`` is False) the viewer is an anonymous administrator and nothing is hidden.
"""

from __future__ import annotations

from collections.abc import Collection, Sequence
from dataclasses import dataclass

from tor_finder.core.models import Channel, Finding, Profile, Watch
from tor_finder.core.service import (
    NotFoundError,
    Service,
    ServiceError,
    WatchData,
    normalize_username,
)

MANAGE = "manage"
VIEW = "view"


class ForbiddenError(ServiceError):
    """The viewer knows the object exists but may not do this (for example change an owner)."""


@dataclass(frozen=True)
class Principal:
    """The viewer. ``username`` is None only when authentication is off."""

    username: str | None
    is_admin: bool
    groups: tuple[str, ...] = ()
    enforced: bool = True


ANONYMOUS_ADMIN = Principal(username=None, is_admin=True, enforced=False)


class Access:
    def __init__(self, service: Service, principal: Principal) -> None:
        self._service = service
        self.principal = principal
        self._roles: dict[int, str] | None = None
        self._profiles: dict[int, Profile] = {}

    # ------------------------------------------------------------------ roles

    def _load(self) -> dict[int, str]:
        if self._roles is None:
            profiles = self._service.list_profiles()
            shared = (
                self._service.shared_profile_ids(self.principal.username)
                if self.principal.username
                else set()
            )
            roles: dict[int, str] = {}
            for profile in profiles:
                if self.principal.is_admin or (
                    self.principal.username is not None and profile.owner == self.principal.username
                ):
                    roles[profile.id] = MANAGE
                elif profile.id in shared:
                    roles[profile.id] = VIEW
            self._profiles = {p.id: p for p in profiles}
            self._roles = roles
        return self._roles

    @property
    def is_admin(self) -> bool:
        return self.principal.is_admin

    def roles(self) -> dict[int, str]:
        """``{profile_id: "manage" | "view"}`` for every profile the viewer can see."""
        return dict(self._load())

    def visible_profiles(self) -> list[tuple[Profile, str]]:
        roles = self._load()
        return [(p, roles[p.id]) for p in self._profiles.values() if p.id in roles]

    def managed_profiles(self) -> list[Profile]:
        return [p for p, role in self.visible_profiles() if role == MANAGE]

    def owned_profiles(self) -> list[Profile]:
        """Profiles whose owner is the viewer (empty when authentication is off)."""
        name = self.principal.username
        return [p for p, _ in self.visible_profiles() if name is not None and p.owner == name]

    def shared_with_viewer(self, profile_id: int) -> bool:
        name = self.principal.username
        return bool(name) and profile_id in self._service.shared_profile_ids(name)

    def profile(self, profile_id: int, *, manage: bool = True) -> Profile:
        """The profile, or ``NotFoundError`` if the viewer may not have it at that level."""
        role = self._load().get(profile_id)
        if role is None or (manage and role != MANAGE):
            raise NotFoundError(f"Profile {profile_id} not found")
        return self._profiles[profile_id]

    # --------------------------------------------------------------- profiles

    def create_profile(self, name: str) -> Profile:
        return self._service.create_profile(name, None, owner=self.principal.username)

    def rename_profile(self, profile_id: int, name: str) -> Profile:
        profile = self.profile(profile_id)
        keep = profile.credentials_secret
        keep = keep if self._service.credentials_file_exists(keep) else None
        return self._service.update_profile(profile_id, name, keep)

    def set_owner(self, profile_id: int, owner: str | None) -> Profile:
        """Administrators only. ``owner`` is validated; blank clears it."""
        self.profile(profile_id)
        if not self.principal.is_admin:
            raise ForbiddenError("only an administrator can change the owner")
        return self._service.set_profile_owner(profile_id, owner)

    def delete_profile(self, profile_id: int) -> None:
        self.profile(profile_id)
        self._service.delete_profile(profile_id)

    async def set_member_credentials(
        self, profile_id: int, id_number: str, password: str
    ) -> Profile:
        self.profile(profile_id)
        return await self._service.set_member_credentials(profile_id, id_number, password)

    async def remove_member_credentials(self, profile_id: int) -> Profile:
        self.profile(profile_id)
        return await self._service.remove_member_credentials(profile_id)

    async def verify_member_login(self, profile_id: int) -> str:
        self.profile(profile_id)
        return await self._service.verify_member_login(profile_id)

    async def reset_member_login(self, profile_id: int) -> Profile:
        self.profile(profile_id)
        return await self._service.reset_member_login(profile_id)

    # ----------------------------------------------------------------- shares

    def shares(self, profile_id: int) -> list[str]:
        self.profile(profile_id)
        return self._service.list_shares(profile_id)

    def add_share(self, profile_id: int, username: str) -> str:
        self.profile(profile_id)
        return self._service.add_share(profile_id, username)

    def remove_share(self, profile_id: int, username: str) -> None:
        self.profile(profile_id)
        self._service.remove_share(profile_id, username)

    def share_candidates(self, profile_id: int) -> list[str]:
        """Names to suggest when sharing: not the owner and not shared with already.

        Suggesting names reveals who uses the application, so administrators get every known
        user, and everybody else only people they already have a sharing relation with: users
        they share their own profiles with, and the owners of profiles shared with them.
        Anything else can still be typed in.
        """
        profile = self.profile(profile_id)
        taken = set(self._service.list_shares(profile_id)) | {profile.owner}
        if self.principal.is_admin:
            known = set(self._service.known_users())
        else:
            known = {
                name
                for managed in self.managed_profiles()
                for name in self._service.list_shares(managed.id)
            }
            known |= {p.owner for p, role in self.visible_profiles() if role == VIEW and p.owner}
        return sorted(known - taken)

    # --------------------------------------------------------------- channels

    def destination_counts(self) -> dict[int, int]:
        """Enabled destinations per profile, for the profiles the viewer manages only."""
        managed = {p.id for p in self.managed_profiles()}
        return {
            pid: n
            for pid, n in self._service.enabled_destination_counts().items()
            if pid in managed
        }

    def channel(self, profile_id: int, channel_id: int) -> Channel:
        self.profile(profile_id)
        channel = self._service.get_channel(channel_id)
        if channel.profile_id != profile_id:
            raise NotFoundError(f"Channel {channel_id} not found")
        return channel

    def create_channel(self, profile_id: int, kind: str, target: str, *, language: str) -> Channel:
        self.profile(profile_id)
        return self._service.create_channel(profile_id, kind, target, language=language)

    def set_channel_enabled(self, profile_id: int, channel_id: int, enabled: bool) -> Channel:
        self.channel(profile_id, channel_id)
        return self._service.set_channel_enabled(channel_id, enabled)

    def delete_channel(self, profile_id: int, channel_id: int) -> None:
        self.channel(profile_id, channel_id)
        self._service.delete_channel(channel_id)

    # ---------------------------------------------------------------- watches

    def list_watches(self, profile_ids: Collection[int] | None = None) -> list[Watch]:
        """Watches of visible profiles, optionally narrowed to ``profile_ids``."""
        ids = self._narrow(profile_ids)
        return self._service.list_watches(profile_ids=ids)

    def watch(self, watch_id: int, *, manage: bool = True) -> Watch:
        watch = self._service.get_watch_or_none(watch_id)
        role = self._load().get(watch.profile_id) if watch is not None else None
        if watch is None or role is None or (manage and role != MANAGE):
            raise NotFoundError(f"Watch {watch_id} not found")
        return watch

    def create_watch(self, data: WatchData) -> Watch:
        self.profile(data.profile_id)
        return self._service.create_watch(data)

    def update_watch(self, watch_id: int, data: WatchData) -> Watch:
        self.watch(watch_id)
        self.profile(
            data.profile_id
        )  # the target profile too: a watch cannot be moved to a foreign one
        return self._service.update_watch(watch_id, data)

    def set_watch_enabled(self, watch_id: int, enabled: bool) -> Watch:
        self.watch(watch_id)
        return self._service.set_watch_enabled(watch_id, enabled)

    def delete_watch(self, watch_id: int) -> None:
        self.watch(watch_id)
        self._service.delete_watch(watch_id)

    def reset_watch(self, watch_id: int) -> Watch:
        self.watch(watch_id)
        return self._service.reset_watch(watch_id)

    async def run_watch_now(self, watch_id: int):  # type: ignore[no-untyped-def]
        self.watch(watch_id)
        return await self._service.run_watch_now(watch_id)

    # --------------------------------------------------------------- findings

    def list_findings(
        self, profile_ids: Collection[int] | None = None, limit: int = 100, *, state: str = "all"
    ) -> list[Finding]:
        return self._service.list_findings(
            limit=limit, state=state, profile_ids=self._narrow(profile_ids)
        )

    def count_findings(self, profile_ids: Collection[int] | None = None) -> dict[str, int]:
        return self._service.count_findings(profile_ids=self._narrow(profile_ids))

    def _narrow(self, profile_ids: Collection[int] | None) -> list[int]:
        visible = set(self._load())
        return sorted(visible if profile_ids is None else visible & set(profile_ids))


__all__: Sequence[str] = (
    "ANONYMOUS_ADMIN",
    "MANAGE",
    "VIEW",
    "Access",
    "ForbiddenError",
    "Principal",
    "normalize_username",
)
