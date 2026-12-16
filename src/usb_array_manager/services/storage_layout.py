"""Two explicit layouts for new four-member deployments, never live conversion."""
from dataclasses import dataclass

from usb_array_manager.services.production_planning import ALIGNMENT, GIB


@dataclass(frozen=True)
class StorageLayout:
    resiliency: str
    copies: int
    columns: int
    name_prefix: str
    label: str
    headroom: int

    @property
    def geometry(self):
        return dict(resiliency=self.resiliency, copies=self.copies,
                    columns=self.columns, provisioning='Fixed')

    def conservative_size(self, members):
        if not isinstance(members, dict) or set(members) != {'1', '2', '3', '4'}:
            raise ValueError('Exactly four production members are required.')
        sizes = [m.get('logical_bytes') for m in members.values()]
        if any(type(size) is not int or size <= self.headroom for size in sizes):
            raise ValueError('Member capacity is insufficient for the selected layout.')
        return ((min(sizes) - self.headroom) * self.columns) // ALIGNMENT * ALIGNMENT


MIRROR = StorageLayout('Mirror', 2, 2, 'USBMirror-', 'Two-way mirror / RAID10-like', 2 * GIB)
SIMPLE = StorageLayout('Simple', 1, 4, 'USBStripe-', 'RAID0 / Simple stripe', 2 * GIB)


def layout_for_mode(mode):
    if type(mode) is not str:
        raise ValueError('An explicit supported storage mode is required.')
    if mode == 'Mirror':
        return MIRROR
    if mode == 'Simple':
        return SIMPLE
    raise ValueError('Only Mirror and Simple modes are supported for new arrays.')


def layout_for_plan(plan):
    """Authorize only an exact profile; numeric/boolean substitutions are invalid."""
    geometry = plan.get('geometry') if isinstance(plan, dict) else None
    if (not isinstance(geometry, dict)
            or set(geometry) != {'resiliency', 'copies', 'columns', 'provisioning'}
            or type(geometry.get('copies')) is not int or type(geometry.get('columns')) is not int
            or type(geometry.get('resiliency')) is not str or type(geometry.get('provisioning')) is not str):
        raise ValueError('Authorized storage geometry is missing or untrusted.')
    layout = layout_for_mode(geometry['resiliency'])
    if geometry != layout.geometry:
        raise ValueError('The requested storage geometry is not a supported exact profile.')
    return layout
