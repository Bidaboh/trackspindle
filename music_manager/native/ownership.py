"""Shared ownership vocabulary. Display labels never grant mutation authority."""
from enum import Enum


class Ownership(str, Enum):
    MANAGED = 'managed'
    EXTERNAL = 'external'
    ADOPTED = 'adopted'
    UNCERTAIN = 'uncertain'
    CONFLICT = 'conflict'
    MISSING = 'missing'
    SUPERSEDED = 'superseded'

    @property
    def label(self):
        return {
            self.MANAGED: 'Managed',
            self.EXTERNAL: 'Externally verified',
            self.ADOPTED: 'Adopted',
            self.UNCERTAIN: 'Ownership uncertain',
            self.CONFLICT: 'Conflicting',
            self.MISSING: 'Missing',
            self.SUPERSEDED: 'Superseded',
        }[self]


def location_state(row):
    if not row.present:
        return Ownership.MISSING
    if row.role not in ('pre-share', 'share', 'jellyfin') or not row.asset_id or not row.track_id:
        return Ownership.UNCERTAIN
    return Ownership.MANAGED if row.managed else Ownership.ADOPTED


def publication_state(pub):
    """Classify the recorded observation only. Workers still verify every write."""
    if pub.state == 'external':
        return Ownership.EXTERNAL
    if pub.state == 'published' and pub.details.get('manifest') and pub.details.get('directory'):
        return Ownership.MANAGED
    if pub.state == 'conflict':
        return Ownership.CONFLICT
    return Ownership.UNCERTAIN
