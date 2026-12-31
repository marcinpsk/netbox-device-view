"""Draw the active artwork of a device, with each installed module in its bay and each connector bound to a component.

Each face is parsed from its verified blob and serialized again, so no stored
bytes reach the page as they are. Every id gets the prefix of its occurrence,
``dv-<view>-d<device pk>[-m<module pk>]...-<face>-``, where the module part
lists each module on the placement path, and the references are rewritten on
the tree. A focus view draws one module again in its own coordinates.
"""

import functools
import logging
import math
import re
from copy import deepcopy
from dataclasses import dataclass, field, replace

import tinycss2
from dcim.models import Module, ModuleBay
from django.utils.safestring import SafeString, mark_safe
from django.utils.text import capfirst
from lxml import etree

from ..components import (
    BINDABLE_MODELS,
    BINDING_MODELS,
    ComponentState,
    component_label,
    device_components,
    find,
    resolve_name,
)
from ..details import (
    FOUND,
    MISSING,
    SEVERAL,
    SINGLE,
    UNRESOLVED,
    Details,
    Entry,
    details_id,
    resolution,
)
from ..models import TYPE_SCOPES, Association, DefinitionRevision
from .manifest import DEVICE_KIND, MODULE_KIND
from .overrides import connector_bindings, part_overrides
from .placement import Rect, place, transform_rect
from .storage import DamagedBlob, read_blob
from .svg import (
    BAY_ATTRIBUTES,
    IDENTITY,
    SVG_NS,
    XLINK_NS,
    canonical_transform,
    multiply,
    parse_fraction,
    parse_view_box,
    safe_parser,
    transform_matrix,
)

logger = logging.getLogger(__name__)

ARTWORK = "artwork"
DAMAGED = "damaged"
# An installed module without drawable artwork: an outline of its bay with the model of its type.
OUTLINE = "outline"


class WarningCode:
    """The code of each warning of a placed module."""

    SIZE_MISMATCH = "size_mismatch"
    NOT_FINITE = "placement_not_finite"
    DAMAGED_ARTWORK = "damaged_artwork"
    DUPLICATE_BAY = "duplicate_bay"
    TOO_DEEP = "too_deep"


# A finite bay can still overflow: x + width, or the transforms of the parents.
_PLACEMENT_NOT_FINITE = (
    "the placement in bay {key} is not a finite number, so the module shows as an"
    " outline."
)
# Modules on one placement path; it keeps the composed face below the nesting depth of HTML parsers.
MAX_MODULE_DEPTH = 8
# The view part of an id: "o" for the overview of a device, "a" for the artwork API, "f<n>" for the n-th focus view.
OVERVIEW = "o"
API = "a"
FOCUS = "f"
_URL = re.compile(r"url\(#([^)]*)\)")
_URL_PROPERTIES = ("fill", "stroke", "clip-path")
_TRANSFORMS = ("transform", "gradientTransform")
_XLINK_HREF = f"{{{XLINK_NS}}}href"
_TITLE = f"{{{SVG_NS}}}title"
_USE = f"{{{SVG_NS}}}use"
# XML 1.0 does not allow these characters, and lxml refuses them; NetBox names can hold them.
_NOT_XML = dict.fromkeys(
    [*range(0x9), 0xB, 0xC, *range(0xE, 0x20), *range(0xD800, 0xE000), 0xFFFE, 0xFFFF]
)
_G, _A, _RECT = (f"{{{SVG_NS}}}{tag}" for tag in ("g", "a", "rect"))
# The attributes of a root svg that place it in its parent; a placed module face gets its own.
_VIEWPORT_ATTRIBUTES = ("x", "y", "width", "height")
# The initial value of each inherited property of the profile: a module does not take them from its parent.
# font-family is not reset, because its initial value depends on the browser.
INHERITED_INITIAL = {
    "fill": "black",
    "fill-opacity": "1",
    "fill-rule": "nonzero",
    "stroke": "none",
    "stroke-width": "1",
    "stroke-opacity": "1",
    "stroke-linecap": "butt",
    "stroke-linejoin": "miter",
    "stroke-dasharray": "none",
    "stroke-dashoffset": "0",
    "stroke-miterlimit": "4",
    "visibility": "visible",
    "clip-rule": "nonzero",
    "font-size": "medium",
    "font-weight": "normal",
    "font-style": "normal",
    "text-anchor": "start",
    "dominant-baseline": "auto",
    "letter-spacing": "normal",
}
# A generated local id starts with "-"; an author id starts with a letter.
_MARKS = "-marks-"
_FOCUS = "-focus-"
_SHAPE = "-shape-"
# A definition in a group can take these properties of the group with an explicit inherit.
_NOT_INHERITED = ("clip-path", "display", "stop-color", "stop-opacity")
# The properties that can hide paint; the focus ring copy drops them and paints black.
_PAINT = frozenset(
    {"fill", "stroke", "opacity", "fill-opacity", "stroke-opacity", "visibility"}
)
# The width of a connector outline as a part of the larger face dimension.
_OUTLINE_WIDTH = 1 / 300
# The outer mark of a connector: its cable status or marked connected, else several or unresolved.
_CABLE_MARKS = {
    "connected": "cable-connected",
    "planned": "cable-planned",
    "decommissioning": "cable-decommissioning",
}
# A cable status that NetBox configuration adds.
CABLE_OTHER = "cable-other"
MARKED = "marked"
# The inner mark of a connector.
DISABLED = "disabled"
# The ring of a connector that has the keyboard focus.
FOCUS_RING = "focus"
LEGEND = (
    ("cable-connected", "Cable connected"),
    ("cable-planned", "Cable planned"),
    ("cable-decommissioning", "Cable decommissioning"),
    (CABLE_OTHER, "Cable with another status"),
    (MARKED, "Marked connected"),
    (DISABLED, "Disabled"),
    (SEVERAL, "Several components"),
    (UNRESOLVED, "No component found"),
)


@dataclass(frozen=True)
class Binding:
    # The component model and name that the binding list gives, with {module} resolved for a module.
    model: type
    name: str
    status: str
    # None for a missing binding.
    state: ComponentState | None


@dataclass(frozen=True)
class Connector:
    key: str
    face: str
    label: str | None
    bindings: tuple[Binding, ...]

    @property
    def resolution(self) -> str:
        return resolution(binding.status for binding in self.bindings)

    @property
    def target(self) -> ComponentState | None:
        """Return the component that a click opens: the only binding when it is found, else None."""
        return self.bindings[0].state if self.resolution == SINGLE else None

    def details(self, prefix, owner=None) -> Details:
        """Return the details of the connector; ``owner`` names the module that has it."""
        entries = tuple(
            Entry(
                component_label(binding.model, binding.name),
                binding.status,
                () if binding.state is None else (binding.state,),
            )
            for binding in self.bindings
        )
        title = f"Connector {self.label or self.key}"
        if owner is not None:
            title = f"{title} · {owner}"
        return Details(details_id(prefix, self.key), title, entries)


@dataclass(frozen=True)
class ArtworkWarning:
    code: str
    message: str


@dataclass(frozen=True)
class PlacedModule:
    """One installed module in a bay of its parent: drawn with its artwork, or as an outline."""

    module: Module
    # The installed module that has the bay; None for a bay of the device.
    parent: Module | None
    bay_key: str
    # The face of the device that shows the module.
    face: str
    representation: str
    # The active revision of the module type, or None.
    revision: DefinitionRevision | None
    # The bay in the coordinates of the device face; None when it is not finite.
    bay: Rect | None
    # The rotation from the module face to the device face.
    rotate: int
    # The id of the group that draws the module, or None; and the prefix of the ids of its face.
    element_id: str | None
    prefix: str
    connectors: tuple[Connector, ...]
    # The ids of the stored module face that the group draws, without the prefix.
    ids: frozenset[str]
    warnings: tuple[ArtworkWarning, ...]

    @property
    def label(self):
        return part_label(self.module)

    def connector_id(self, key) -> str | None:
        return self.prefix + key if key in self.ids else None


def part_label(module) -> str:
    """Return the name of an installed module, for example "ACME NM-2X in Network Module"."""
    return f"{module.module_type.full_name} in {module.module_bay.name}"


@dataclass(frozen=True)
class RenderedFace:
    name: str
    # The prefix of every id in the face.
    prefix: str
    svg: SafeString
    # The ids of the stored face that the face draws, without the prefix.
    ids: frozenset[str]
    # The details of each connector that the face draws; none for a plain face.
    details: tuple[Details, ...] = ()
    # The warnings of the modules that the face shows.
    warnings: tuple[ArtworkWarning, ...] = ()

    @property
    def label(self):
        return capfirst(self.name)

    @property
    def view(self) -> str:
        """Return the view part of the ids of the face."""
        return self.prefix.split("-")[1]

    def element_id(self, key) -> str | None:
        """Return the id of the element ``key`` in the face, or None when the face does not draw it."""
        return self.prefix + key if key in self.ids else None


@dataclass(frozen=True)
class Focus:
    """A module drawn with artwork, in a view of its own: its face in its own coordinates."""

    module: PlacedModule
    ident: str
    # The id of the overview of the device.
    overview: str
    face: RenderedFace
    # The focus views of the modules on the placement path above the module, outermost first.
    parents: tuple["Focus", ...]

    @property
    def parent_ident(self) -> str:
        """Return the id of the view that Escape goes back to."""
        return self.parents[-1].ident if self.parents else self.overview


@dataclass(frozen=True)
class AssemblyNode:
    """A placed module in the assembly navigation, with its focus view or None for an outline."""

    module: PlacedModule
    focus: Focus | None
    children: tuple["AssemblyNode", ...]


@dataclass(frozen=True)
class Part:
    """The artwork of one device: its faces in physical order, or none when a blob is damaged."""

    device: object
    representation: str
    revision: DefinitionRevision
    # The id of the overview of the device.
    ident: str
    faces: tuple[RenderedFace, ...]
    connectors: tuple[Connector, ...]
    # Each installed module that a face shows, parents before their children.
    modules: tuple[PlacedModule, ...] = ()
    # The focus view of each module that a face draws with artwork; none for a plain face.
    focus_views: tuple[Focus, ...] = ()

    @property
    def damaged(self):
        return self.representation == DAMAGED

    @property
    def assembly(self) -> tuple[AssemblyNode, ...]:
        """Return the tree of the placed modules below the device."""
        views = {focus.module.module.pk: focus for focus in self.focus_views}
        children = {}
        for placed in self.modules:
            parent = None if placed.parent is None else placed.parent.pk
            children.setdefault(parent, []).append(placed)

        def nodes(parent):
            return tuple(
                AssemblyNode(
                    placed, views.get(placed.module.pk), nodes(placed.module.pk)
                )
                for placed in children.get(parent, ())
            )

        return nodes(None)


@dataclass(frozen=True)
class _FaceTree:
    """The parsed tree of a face, and the definitions that the renderer adds to it."""

    prefix: str
    # {stored id: element}
    elements: dict[str, etree._Element]
    defs: etree._Element
    # The stored ids of the elements that have a copy without paint in ``defs``.
    copied: set[str] = field(default_factory=set)


def has_active_artwork(device_type_id) -> bool:
    return Association.objects.filter(device_type=device_type_id).exists()


def active_revisions(kind, type_ids) -> dict[int, DefinitionRevision]:
    """Return {type id: active revision} for the device types or module types (by definition ``kind``) that have one."""
    scope = TYPE_SCOPES[kind]
    # Rendering needs no permission on the association or the revision.
    return {
        scope.id_of(association): association.revision
        for association in Association.objects.filter(
            scope.among(type_ids)
        ).select_related("revision__definition")
    }


def resolve_device(device, revision, user, view=OVERVIEW, plain=False) -> Part:
    """Return the artwork Part of ``device`` with the components and modules that ``user`` can view.

    The connectors bind with the overrides of each part and its type. A
    ``plain`` face has no class, links or marks.
    """
    composer = _Composer(device, user, plain)
    try:
        data = _face_data(revision)
    except DamagedBlob as exc:
        data = None
        current = active_revisions(DEVICE_KIND, [device.device_type_id]).get(
            device.device_type_id
        )
        if current is not None and current.pk != revision.pk:
            # Another activation, then a delete of the revision, removed its files after the read.
            revision, data = current, _read_faces(current)
        else:
            logger.warning("Artwork of revision %s is damaged: %s", revision.pk, exc)
    connectors = composer.connectors(revision, device)
    part_id = f"dv-{view}-d{device.pk}"
    if data is None:
        return Part(device, DAMAGED, revision, part_id, (), connectors)
    faces = tuple(
        composer.root_face(part_id, face, data[face], revision, connectors)
        for face in revision.face_names
    )
    modules = tuple(composer.modules)
    focus_views = () if plain else composer.focus_views(device, part_id, modules)
    return Part(
        device, ARTWORK, revision, part_id, faces, connectors, modules, focus_views
    )


def _face_data(revision) -> dict[str, bytes]:
    """Return {face: SVG bytes} of a revision; raise DamagedBlob when a face file is damaged or missing."""
    blobs = {file.path: file.blob for file in revision.files.select_related("blob")}
    data = {}
    for face in revision.face_names:
        path = revision.manifest["faces"][face]["file"]
        if path not in blobs:
            raise DamagedBlob(f"{path} is not a file of the revision.")
        data[face] = read_blob(blobs[path])
    return data


def _read_faces(revision) -> dict[str, bytes] | None:
    """Return {face: SVG bytes} of a revision, or None when a stored file is damaged or missing."""
    try:
        return _face_data(revision)
    except DamagedBlob as exc:
        logger.warning("Artwork of revision %s is damaged: %s", revision.pk, exc)
        return None


@dataclass(frozen=True)
class _Scope:
    """The part whose face has a bay: the device, or an installed module."""

    # None for the device.
    module: Module | None
    part_id: str
    # The face of the device that shows the part.
    face: str
    # From the face coordinates of the part to the device face.
    matrix: tuple
    rotate: int
    # The number of modules on the placement path: 0 for the device.
    depth: int


class _Composer:
    """Draw the faces of one device, with each installed module that the user can view in its bay."""

    def __init__(self, device, user, plain):
        self.plain = plain
        self.states = device_components(device, user, BINDABLE_MODELS)
        modules = list(
            Module.objects.restrict(user, "view")
            .filter(device=device)
            .select_related("module_bay", "module_type__manufacturer")
        )
        visible_bays = set(
            ModuleBay.objects.restrict(user, "view")
            .filter(device=device)
            .values_list("pk", flat=True)
        )
        by_pk = {module.pk: module for module in modules}
        # {(module pk of the bay or None, bay name): installed module}
        self.installed = {}
        for module in modules:
            bay = module.module_bay
            if bay.pk not in visible_bays:
                continue
            # NetBox resolves {module} through these objects, so the walk makes no query.
            if bay.module_id in by_pk:
                bay.module = by_pk[bay.module_id]
            self.installed[(bay.module_id, bay.name)] = module
        self.revisions = active_revisions(
            MODULE_KIND, {module.module_type_id for module in modules}
        )
        self.overrides = part_overrides([device, *modules])
        self.faces = {}
        self.modules = []

    def connectors(self, revision, part) -> tuple[Connector, ...]:
        """Return the connectors of ``revision`` for a device or an installed module."""
        bindings = connector_bindings(revision, part, self.overrides)
        module = part if isinstance(part, Module) else None
        return tuple(
            _connector(key, item, bindings[key], self.states, module)
            for key, item in sorted(revision.manifest["connectors"].items())
        )

    def focus_views(self, device, part_id, modules) -> tuple[Focus, ...]:
        """Return the focus view of each module of ``modules`` that has artwork, in order."""
        views = {}
        for placed in modules:
            if placed.representation != ARTWORK:
                continue
            parent = None if placed.parent is None else views[placed.parent.pk]
            parents = () if parent is None else (*parent.parents, parent)
            path = [*(p.module.module for p in parents), placed.module]
            ident = f"dv-{FOCUS}{len(views) + 1}-d{device.pk}" + "".join(
                f"-m{module.pk}" for module in path
            )
            [face] = placed.revision.face_names
            first = len(self.modules)
            rendered = self.root_face(
                ident,
                face,
                self.face_data(placed.revision)[face],
                placed.revision,
                placed.connectors,
                placed.module,
                len(path),
            )
            # The overview already lists the modules that the focus view draws again.
            del self.modules[first:]
            views[placed.module.pk] = Focus(placed, ident, part_id, rendered, parents)
        return tuple(views.values())

    def root_face(
        self, part_id, face, data, revision, connectors, module=None, depth=0
    ) -> RenderedFace:
        """Draw ``face`` of the device, or of ``module`` at ``depth`` in its own coordinates, with the modules in its bays."""
        prefix = f"{part_id}-{face}-"
        root, elements = _parse_face(data, prefix)
        for name in _VIEWPORT_ATTRIBUTES:
            root.attrib.pop(name, None)
        view_box = parse_view_box(root.get("viewBox").strip())
        # Module faces keep the outline width of the device face: placement does not scale.
        self.outline_width = max(view_box[2:]) * _OUTLINE_WIDTH
        first = len(self.modules)
        self.compose(
            root,
            elements,
            revision,
            face,
            _Scope(module, part_id, face, IDENTITY, 0, depth),
        )
        placed = self.modules[first:]
        connectors = [c for c in connectors if c.face == face]
        details = ()
        if not self.plain:
            root.set("class", "dv-artwork-face")
            _mark_connectors(
                root, prefix, connectors, elements, view_box, self.outline_width
            )
            owner = None if module is None else part_label(module)
            details = (
                *(c.details(prefix, owner) for c in connectors if c.key in elements),
                *(
                    c.details(child.prefix, child.label)
                    for child in placed
                    for c in child.connectors
                    if c.key in child.ids
                ),
            )
        # lxml escapes text and attribute values, so the markup holds no stored bytes as they are.
        svg = mark_safe(etree.tostring(_unprefixed(root), encoding="unicode"))
        warnings = tuple(w for child in placed for w in child.warnings)
        return RenderedFace(face, prefix, svg, frozenset(elements), details, warnings)

    def compose(self, root, elements, revision, face, scope):
        """Draw the installed module of each bay of ``revision`` on ``face`` into ``root``."""
        # {module bay name: bay keys}; with {module}, two keys can name one module bay.
        mapped = {}
        for key, item in sorted(revision.manifest["bays"].items()):
            # A bay in title or desc is not drawn.
            if item["face"] != face or key not in elements:
                continue
            name = item["module_bay"]
            if scope.module is not None:
                name = resolve_name(ModuleBay, name, scope.module)
            mapped.setdefault(name, []).append(key)
        owner = None if scope.module is None else scope.module.pk
        for name, (key, *others) in mapped.items():
            module = self.installed.get((owner, name))
            # An empty bay draws nothing more: the parent artwork shows the slot.
            if module is not None:
                rotate = revision.manifest["bays"][key]["rotate"]
                self.place(elements[key], key, rotate, module, scope, others)

    def place(self, rect, key, rotate, module, scope, others=()):
        """Draw ``module`` over the bay ``rect`` of ``scope``, and its own bays inside it.

        ``others`` are the later bay keys that name the same module bay; they draw nothing.
        """
        revision = self.revisions.get(module.module_type_id)
        inner = _Scope(
            module,
            f"{scope.part_id}-m{module.pk}",
            scope.face,
            scope.matrix,
            (scope.rotate + rotate) % 360,
            scope.depth + 1,
        )
        label = part_label(module)
        warnings = []

        def warn(code, text):
            warnings.append(ArtworkWarning(code, f"{label}: {text}"))

        if others:
            warn(
                WarningCode.DUPLICATE_BAY,
                f"the bays {key} and {', '.join(others)} map to the module bay"
                f" {module.module_bay.name}, so the module shows only in {key}.",
            )
        connectors = () if revision is None else self.connectors(revision, module)
        # The children come after their parent, so the parent takes this index.
        index = len(self.modules)
        bay = Rect(*(float(rect.get(name, "0")) for name in BAY_ATTRIBUTES))
        absolute, drawn, element_id = None, None, None
        if not _finite(*vars(bay).values()):
            warn(
                WarningCode.NOT_FINITE,
                f"the bay {key} has a position or size that is not a finite number,"
                " so the module is not drawn.",
            )
        else:
            group = self.module_group(rect, inner.part_id, bay)
            element_id = inner.part_id
            absolute = transform_rect(scope.matrix, bay)
            if not _finite(*vars(absolute).values()):
                warn(WarningCode.NOT_FINITE, _PLACEMENT_NOT_FINITE.format(key=key))
                absolute = None
            elif inner.depth > MAX_MODULE_DEPTH:
                warn(
                    WarningCode.TOO_DEEP,
                    f"the module is more than {MAX_MODULE_DEPTH} modules deep, so it"
                    " shows as an outline.",
                )
            elif revision is not None:
                drawn = self.artwork(
                    group, bay, rotate, revision, connectors, inner, key, warn
                )
            if drawn is None:
                self.outline(group, bay, module)
            if not self.plain:
                self.focus_ring(group, bay)
        prefix, ids = drawn or ("", frozenset())
        self.modules.insert(
            index,
            PlacedModule(
                module=module,
                parent=scope.module,
                bay_key=key,
                face=scope.face,
                representation=OUTLINE if drawn is None else ARTWORK,
                revision=revision,
                bay=absolute,
                rotate=inner.rotate,
                element_id=element_id,
                prefix=prefix,
                connectors=connectors,
                ids=ids,
                warnings=tuple(warnings),
            ),
        )

    def module_group(self, rect, part_id, bay):
        """Return the group of a module, clipped to its bay, after the top-level element of the parent face that holds the bay."""
        clip = f"{part_id}--clip"
        group = etree.Element(
            _G, {"id": part_id, "clip-path": f"url(#{clip})", **INHERITED_INITIAL}
        )
        etree.SubElement(
            etree.SubElement(group, f"{{{SVG_NS}}}clipPath", id=clip),
            _RECT,
            _rect_attributes(bay),
        )
        # Outside the groups of the bay, so their opacity, clip and display do not reach the module.
        top = rect
        while top.getparent().getparent() is not None:
            top = top.getparent()
        top.addnext(group)
        return group

    def artwork(self, group, bay, rotate, revision, connectors, scope, key, warn):
        """Draw the artwork of the module of ``scope`` into ``group``; return (prefix, ids), or None when it cannot."""
        data = self.face_data(revision)
        if data is None:
            warn(
                WarningCode.DAMAGED_ARTWORK,
                f"a stored file of the active {revision.definition.key} revision is"
                " missing or does not match its digest. Import the revision again.",
            )
            return None
        [face] = revision.face_names
        prefix = f"{scope.part_id}-{face}-"
        child, elements = _parse_face(data[face], prefix)
        view_box = parse_view_box(child.get("viewBox").strip())
        placement = place(view_box, bay, rotate)
        nested = (
            None
            if placement.matrix is None
            else multiply(scope.matrix, placement.matrix)
        )
        if nested is None or not _finite(*nested):
            warn(WarningCode.NOT_FINITE, _PLACEMENT_NOT_FINITE.format(key=key))
            return None
        if placement.size_mismatch:
            warn(
                WarningCode.SIZE_MISMATCH,
                f"the artwork is {_number(placement.size[0])} ×"
                f" {_number(placement.size[1])} mm, but the bay {key} is"
                f" {_number(bay.width)} × {_number(bay.height)} mm.",
            )
        self.compose(child, elements, revision, face, replace(scope, matrix=nested))
        if not self.plain:
            drawn = [c for c in connectors if c.face == face]
            _mark_connectors(
                child, prefix, drawn, elements, view_box, self.outline_width
            )
            body = self.body(group, scope.module, "dv-artwork-module-body")
            etree.SubElement(body, _RECT, {**_rect_attributes(bay), "fill": "none"})
        # The module root stays a viewport, so its percentage lengths keep their meaning.
        min_x, min_y, width, height = view_box
        child.attrib.update(
            zip(
                _VIEWPORT_ATTRIBUTES,
                ("0", "0", _number(width), _number(height)),
                strict=True,
            )
        )
        # The viewport maps the viewBox origin to 0, 0: the transform moves it back.
        matrix = multiply(placement.matrix, (1, 0, 0, 1, min_x, min_y))
        art = etree.SubElement(
            group, _G, transform=f"matrix({' '.join(map(_number, matrix))})"
        )
        if not self.plain:
            art.set("class", "dv-artwork-module-art")
        art.append(child)
        return prefix, frozenset(elements)

    def face_data(self, revision) -> dict[str, bytes] | None:
        if revision.pk not in self.faces:
            self.faces[revision.pk] = _read_faces(revision)
        return self.faces[revision.pk]

    def body(self, group, module, classes):
        """Return the link of a module body to its record; a plain face has a group instead."""
        if self.plain:
            return etree.SubElement(group, _G)
        body = etree.SubElement(
            group, _A, {"class": classes, "href": module.get_absolute_url()}
        )
        etree.SubElement(body, _TITLE).text = _xml_text(f"Module {part_label(module)}")
        return body

    def focus_ring(self, group, bay):
        """Draw the focus ring of the module body last in its group and inside its bay, so no artwork or clip hides it."""
        # A narrow bay gets a thinner ring, so the ring rect keeps an area.
        width = min(self.outline_width, bay.width / 3, bay.height / 3)
        inside = Rect(
            bay.x + width / 2, bay.y + width / 2, bay.width - width, bay.height - width
        )
        etree.SubElement(
            group,
            _RECT,
            {
                **_rect_attributes(inside),
                "class": "dv-artwork-focus-ring dv-artwork-focus-frame",
                "fill": "none",
                "stroke": "#0d6efd",
                "stroke-width": _number(width),
                "pointer-events": "none",
                "aria-hidden": "true",
            },
        )

    def outline(self, group, bay, module):
        """Draw the module as an outline of its bay with the name of its type."""
        body = self.body(group, module, "dv-artwork-module-body dv-artwork-outline")
        # The plain face of the API has no page CSS, so it needs these colours; the page CSS sets theme colours.
        etree.SubElement(
            body,
            _RECT,
            {
                **_rect_attributes(bay),
                "fill": "#f8f9fa",
                "stroke": "#6c757d",
                "stroke-width": _number(self.outline_width),
            },
        )
        name = module.module_type.model
        # The label is not turned with the bay, so it stays readable.
        size = min(bay.height * 0.4, bay.width * 0.9 / (0.6 * max(len(name), 1)))
        x, y = bay.x + bay.width / 2, bay.y + bay.height / 2
        # A finite bay can have a centre that overflows; the outline then has no label.
        if not _finite(x, y, size):
            return
        text = etree.SubElement(
            body,
            f"{{{SVG_NS}}}text",
            {
                "x": _number(x),
                "y": _number(y),
                "font-size": _number(size),
                "font-family": "sans-serif",
                "text-anchor": "middle",
                "dominant-baseline": "central",
                "fill": "#212529",
            },
        )
        text.text = _xml_text(name)


def _finite(*values) -> bool:
    return all(map(math.isfinite, values))


def _number(value) -> str:
    # Adding 0 turns -0.0 into 0.0.
    return f"{value + 0:.12g}"


def _rect_attributes(rect: Rect) -> dict[str, str]:
    return {name: _number(getattr(rect, name)) for name in BAY_ATTRIBUTES}


def _connector(key, item, resolved, states, module=None) -> Connector:
    """Return the connector of manifest ``item`` with the ``resolved`` binding list, in the scope of ``module``."""
    bindings = []
    for binding in resolved:
        model = BINDING_MODELS[binding["component"]]
        found = find(states, model, binding["name"], module)
        # The page and the API name what NetBox calls the component of this module.
        name = binding["name"]
        if module is not None:
            name = resolve_name(model, name, module) or name
        # A component name is unique per type on one device, so one match at most.
        bindings.append(
            Binding(model, name, FOUND, found[0])
            if found
            else Binding(model, name, MISSING, None)
        )
    return Connector(key, item["face"], item.get("label"), tuple(bindings))


def _parse_face(data: bytes, prefix: str):
    """Return the parsed face with the prefix on each id and reference, and {stored id: element} of what it draws."""
    root = etree.fromstring(data, safe_parser(remove_comments=True, remove_pis=True))
    # HTML parses the content of title and desc as HTML, so they keep only their text.
    for element in root.iter(f"{{{SVG_NS}}}title", f"{{{SVG_NS}}}desc"):
        text = "".join(element.itertext())
        element[:] = []
        element.text = _xml_text(text)
    elements = {}
    for element in root.iter(etree.Element):
        ident = element.get("id")
        if ident is not None:
            elements[ident] = element
            element.set("id", prefix + ident)
        _rewrite_references(element, prefix)
        # The filter regions use the same parsed transforms as the browser.
        for name in _TRANSFORMS:
            value = element.get(name)
            if value is not None:
                element.set(name, canonical_transform(value))
    return root, elements


def _mark_connectors(root, prefix, connectors, elements, view_box, outline_width):
    """Mark each connector with its facts, and link it to its component when it has one."""
    _move_zero_opacity(elements)
    defs = etree.Element(f"{{{SVG_NS}}}defs")
    tree = _FaceTree(prefix, elements, defs)
    for connector in connectors:
        # A connector in title or desc is gone: a browser does not draw it either.
        element = elements.get(connector.key)
        if element is None:
            continue
        outer, inner = _marks(connector)
        marks = ring = None
        space = _filter_space(view_box, _user_space(element), outline_width)
        if space is not None:
            if outer or inner:
                marks = _MarkFilter(f"{prefix}{_MARKS}{connector.key}", *space).draw(
                    outer, inner
                )
                defs.append(marks)
            ring = _MarkFilter(f"{prefix}{_FOCUS}{connector.key}", *space).focus_ring()
            defs.append(ring)
        _wrap(element, connector, tree, outer, inner, marks, ring)
    if len(defs):
        root.insert(0, defs)


def _move_zero_opacity(elements):
    """Move an opacity of zero from each group around a connector to its children.

    The artwork draws the same, and the painted copies next to the connector show.
    """
    connectors = {e for ident, e in elements.items() if ident.startswith("con-")}
    # The connectors and their ancestors, each ancestor before what it holds.
    path = dict.fromkeys(
        node
        for connector in connectors
        for node in (*reversed(list(connector.iterancestors())), connector)
    )
    for group in path:
        if group in connectors or not _has_zero_opacity(group):
            continue
        _drop_properties(group, {"opacity"})
        hidden = None
        for child in list(group.iterchildren(etree.Element)):
            if child in path:
                _drop_properties(child, {"opacity"})
                child.set("opacity", "0")
                hidden = None
            elif child.tag not in (_TITLE, f"{{{SVG_NS}}}desc"):
                # A use can draw this child elsewhere, so a group around it takes the opacity.
                if hidden is None:
                    hidden = etree.Element(
                        f"{{{SVG_NS}}}g",
                        {**dict.fromkeys(_NOT_INHERITED, "inherit"), "opacity": "0"},
                    )
                    child.addprevious(hidden)
                hidden.append(child)


def _has_zero_opacity(element) -> bool:
    value = element.get("opacity", "1")
    for declaration in _declarations(element.get("style", "")):
        if declaration.lower_name == "opacity":
            value = tinycss2.serialize(declaration.value)
    value = value.strip()
    return value != "inherit" and parse_fraction(value) == 0


def _declarations(style: str):
    return tinycss2.parse_declaration_list(
        style, skip_comments=True, skip_whitespace=True
    )


def _drop_properties(element, names):
    """Remove the properties ``names`` from the attributes and the style of ``element``."""
    for name in names:
        element.attrib.pop(name, None)
    style = element.get("style")
    if style is not None:
        kept = ";".join(
            f"{declaration.lower_name}:{tinycss2.serialize(declaration.value)}"
            for declaration in _declarations(style)
            if declaration.lower_name not in names
        )
        if kept:
            element.set("style", kept)
        else:
            del element.attrib["style"]


def _marks(connector) -> tuple[str | None, bool]:
    """Return the outer mark of a connector and whether it has the inner disabled mark."""
    target = connector.target
    if target is None:
        return connector.resolution, False
    if target.cable_status:
        outer = _CABLE_MARKS.get(target.cable_status, CABLE_OTHER)
    else:
        outer = MARKED if target.marked_connected else None
    return outer, target.enabled is False


def _unprefixed(element, parent=None):
    """Return a copy in the default SVG namespace; HTML reads a prefixed name as an unknown element."""
    if parent is None:
        copy = etree.Element(element.tag, nsmap={None: SVG_NS})
    else:
        copy = etree.SubElement(parent, element.tag)
    copy.attrib.update(element.attrib)
    copy.text, copy.tail = element.text, element.tail
    for child in element:
        _unprefixed(child, copy)
    return copy


def _rewrite_references(element, prefix: str):
    href = element.attrib.pop(_XLINK_HREF, None) or element.get("href")
    if href is not None:
        element.set("href", f"#{prefix}{href[1:]}")
    for name in _URL_PROPERTIES:
        value = element.get(name)
        if value is not None:
            element.set(name, _URL.sub(rf"url(#{prefix}\1)", value))
    style = element.get("style")
    if style is not None:
        element.set("style", _rewrite_style(style, prefix))


def _rewrite_style(style: str, prefix: str) -> str:
    return ";".join(
        declaration.lower_name
        + ":"
        + "".join(_style_token(token, prefix) for token in declaration.value)
        for declaration in _declarations(style)
    )


def _style_token(token, prefix: str) -> str:
    # The profile accepts only url(#id) as a URL in a style.
    if token.type == "url":
        return f"url(#{prefix}{token.value[1:]})"
    return tinycss2.serialize([token])


def _wrap(element, connector, tree, outer, inner, marks, ring):
    """Wrap the connector element in a link to its component, or in a button that opens its details."""
    target = connector.target
    if target is None:
        wrapper = etree.Element(
            f"{{{SVG_NS}}}g", tabindex="0", role="button", **{"aria-haspopup": "dialog"}
        )
    else:
        wrapper = etree.Element(f"{{{SVG_NS}}}a")
        wrapper.set("href", target.component.get_absolute_url())
    classes = ["dv-artwork-connector"]
    if outer:
        classes.append(f"dv-artwork-{outer}")
    if inner:
        classes.append(f"dv-artwork-{DISABLED}")
    wrapper.set("class", " ".join(classes))
    wrapper.set("data-dv-details", details_id(tree.prefix, connector.key))
    title = _title(connector)
    # A browser shows the title nearest to the hovered element, so each title names the facts.
    for own in element.iter(_TITLE):
        own.text = _xml_text(f"{own.text} · {title}" if own.text else title)
    etree.SubElement(wrapper, _TITLE).text = _xml_text(title)
    wrapper.tail, element.tail = element.tail, None
    element.addprevious(wrapper)
    wrapper.append(element)
    # A connector can have no paint, so each filter draws from a painted copy of its shape.
    if marks is not None:
        _painted_copy(wrapper, element, marks, "dv-artwork-marks", tree)
    if ring is not None:
        # WebKit paints no outline on an SVG element, so the page CSS shows this ring on focus.
        _painted_copy(wrapper, element, ring, "dv-artwork-focus-ring", tree)


def _painted_copy(wrapper, element, found, css_class, tree):
    """Append to ``wrapper`` a group that draws the filter ``found`` from a painted copy of ``element``."""
    etree.SubElement(
        wrapper,
        f"{{{SVG_NS}}}g",
        {
            "class": css_class,
            "filter": f"url(#{found.get('id')})",
            "fill": "#000",
            "stroke": "#000",
            "fill-opacity": "1",
            "stroke-opacity": "1",
            "visibility": "visible",
            "aria-hidden": "true",
        },
    ).append(_shape(element, tree))


def _shape(element, tree):
    """Return a copy of the connector without ids, titles and paint; the ring draws its shape."""
    shape = deepcopy(element)
    shape.tail = None
    for text in list(shape.iterdescendants(_TITLE, f"{{{SVG_NS}}}desc")):
        _remove_keeping_tail(text)
    for node in shape.iter(etree.Element):
        node.attrib.pop("id", None)
        _drop_properties(node, _PAINT)
    # A use draws with the paint of its target, so the copy refers to a target without paint.
    for use in shape.iter(_USE):
        href = use.get("href")
        if href is not None:
            use.set("href", f"#{_paintless(href[1:].removeprefix(tree.prefix), tree)}")
    return shape


def _remove_keeping_tail(node) -> None:
    """Remove ``node``; lxml removes its tail too, and the tail is text that the parent draws."""
    parent, previous = node.getparent(), node.getprevious()
    if node.tail:
        if previous is not None:
            previous.tail = _xml_text((previous.tail or "") + node.tail)
        else:
            parent.text = _xml_text((parent.text or "") + node.tail)
    parent.remove(node)


def _paintless(ident: str, tree) -> str:
    """Return the id of the copy without paint of the element with the stored id ``ident``; it makes one copy per element."""
    copy_id = f"{tree.prefix}{_SHAPE}{ident}"
    if ident not in tree.copied:
        tree.copied.add(ident)
        copy = _shape(tree.elements[ident], tree)
        copy.set("id", copy_id)
        tree.defs.append(copy)
    return copy_id


def _title(connector) -> str:
    """Return each fact of the connector as text, so no fact depends on colour alone."""
    target = connector.target
    if target is None:
        if connector.resolution == SEVERAL:
            names = ", ".join(
                component_label(b.model, b.name) for b in connector.bindings
            )
            return f"Several components: {names}"
        names = ", ".join(
            component_label(b.model, b.name)
            for b in connector.bindings
            if b.status == MISSING
        )
        return f"No component: {names}"
    facts = []
    if target.enabled is not None:
        facts.append("enabled" if target.enabled else "disabled")
    facts.append(f"cable {target.cable_status}" if target.cable_status else "no cable")
    if target.marked_connected:
        facts.append("marked connected")
    if target.path_complete is not None:
        facts.append("path complete" if target.path_complete else "path incomplete")
    if target.peer_labels:
        peers = "peer" if len(target.peer_labels) == 1 else "peers"
        facts.append(f"{peers} {', '.join(target.peer_labels)}")
    component = target.component
    return f"{component_label(type(component), component.name)}: {', '.join(facts)}"


def _xml_text(value: str) -> str:
    """Return ``value`` without the characters that XML 1.0 does not allow."""
    return value.translate(_NOT_XML)


def _user_space(element):
    """Return the matrix from the user space of the element's parent to face coordinates."""
    matrix = IDENTITY
    for ancestor in reversed(list(element.iterancestors())):
        value = ancestor.get("transform")
        if value is not None:
            matrix = multiply(matrix, transform_matrix(value))
    return matrix


def _filter_space(view_box, matrix, outline_width):
    """Return (region, radii) of a filter in the user space that ``matrix`` maps to the face.

    The region covers the face, and the radii are ``outline_width``, in face
    units, on each local axis. None when the matrix cannot be inverted: the
    connector is not drawn.
    """
    a, b, c, d, e, f = matrix
    determinant = a * d - b * c
    if not math.isfinite(determinant) or determinant == 0:
        return None
    min_x, min_y, width, height = view_box
    # The face corners in the local user space.
    corners = [
        (
            (d * (x - e) - c * (y - f)) / determinant,
            (a * (y - f) - b * (x - e)) / determinant,
        )
        for x in (min_x, min_x + width)
        for y in (min_y, min_y + height)
    ]
    xs, ys = [x for x, _ in corners], [y for _, y in corners]
    region = (min(xs), min(ys), max(xs) - min(xs), max(ys) - min(ys))
    # Each local axis keeps the face outline width: divide by the face length of its unit vector.
    radii = (outline_width / math.hypot(a, b), outline_width / math.hypot(c, d))
    if not all(math.isfinite(value) for value in (*region, *radii)):
        return None
    return region, radii


class _MarkFilter:
    """Build the filter primitives of the marks; each length is a multiple of the outline width."""

    def __init__(self, ident, region, radii):
        self.region, self.radii = region, radii
        self.element = etree.Element(
            f"{{{SVG_NS}}}filter",
            id=ident,
            filterUnits="userSpaceOnUse",
            **_box(region),
        )
        self.results = 0

    def draw(self, outer, inner) -> etree._Element:
        """Draw only the marks around and inside the source, without the source."""
        layers = []
        if outer is not None:
            layers.append(self.paint(self.outer_ring(outer), outer))
        if inner:
            band = self.cut("SourceAlpha", self.grow(1, "erode"))
            layers.append(self.paint(self.keep(band, self.checker(1.5)), DISABLED))
        merge = etree.SubElement(self.element, f"{{{SVG_NS}}}feMerge")
        for layer in layers:
            etree.SubElement(merge, f"{{{SVG_NS}}}feMergeNode", {"in": layer})
        return self.element

    def focus_ring(self) -> etree._Element:
        """Draw only the focus ring around the source, without the source."""
        self.paint(self.cut(self.grow(1), "SourceAlpha"), FOCUS_RING)
        return self.element

    def outer_ring(self, mark) -> str:
        edge = self.cut(self.grow(1), "SourceAlpha")
        if mark == "cable-connected":
            return edge
        if mark == "cable-planned":
            return self.keep(edge, self.checker(2))
        if mark == "cable-decommissioning":
            return self.keep(edge, self.checker(1))
        if mark == CABLE_OTHER:
            return self.keep(edge, self.checker(4))
        far = self.cut(self.grow(2.25), self.grow(1.5))
        if mark == MARKED:
            near = self.cut(self.grow(0.75), "SourceAlpha")
            return self.add("feComposite", {"in": near, "in2": far, "operator": "over"})
        if mark == SEVERAL:
            return far
        if mark == UNRESOLVED:
            return self.keep(far, self.checker(2))
        raise ValueError(f"unknown mark {mark!r}")

    def add(self, tag, attributes) -> str:
        self.results += 1
        result = f"m{self.results}"
        etree.SubElement(
            self.element, f"{{{SVG_NS}}}{tag}", {**attributes, "result": result}
        )
        return result

    def grow(self, times, operator="dilate") -> str:
        rx, ry = (radius * times for radius in self.radii)
        return self.add(
            "feMorphology",
            {"in": "SourceAlpha", "operator": operator, "radius": f"{rx:g} {ry:g}"},
        )

    def cut(self, source, hole) -> str:
        # Subtract the alpha: "out" keeps a·(1 − a) inside a translucent connector.
        return self.add(
            "feComposite",
            {
                "in": source,
                "in2": hole,
                "operator": "arithmetic",
                "k2": "1",
                "k3": "-1",
            },
        )

    def keep(self, source, mask) -> str:
        return self.add("feComposite", {"in": source, "in2": mask, "operator": "in"})

    def checker(self, times) -> str:
        """Return a checkerboard of squares ``times`` outline widths wide; a ring through it is dashed."""
        x, y = self.region[:2]
        width, height = (radius * times for radius in self.radii)
        squares = [
            self.add(
                "feFlood",
                {"flood-color": "#000", **_box((sx, sy, width, height))},
            )
            for sx, sy in ((x, y), (x + width, y + height))
        ]
        tile = self.add(
            "feComposite",
            {
                "in": squares[0],
                "in2": squares[1],
                "operator": "over",
                **_box((x, y, 2 * width, 2 * height)),
            },
        )
        return self.add("feTile", {"in": tile})

    def paint(self, mask, mark) -> str:
        # The page CSS gives each mark the colour of the NetBox theme.
        flood = self.add("feFlood", {"class": f"dv-artwork-flood-{mark}"})
        return self.keep(flood, mask)


def _box(values) -> dict[str, str]:
    """Return the x, y, width and height attributes of a filter or a primitive."""
    return dict(
        zip(("x", "y", "width", "height"), (f"{v:g}" for v in values), strict=True)
    )


@functools.cache
def legend() -> tuple[tuple[str, SafeString], ...]:
    """Return (label, swatch SVG) for each mark, drawn with the filters of the faces."""
    items = []
    for mark, label in LEGEND:
        outer, inner = (None, True) if mark == DISABLED else (mark, False)
        marks = _MarkFilter(f"dv-legend-{mark}", (0, 0, 32, 20), (1.5, 1.5)).draw(
            outer, inner
        )
        svg = etree.Element(
            f"{{{SVG_NS}}}svg",
            {
                "class": "dv-artwork-swatch",
                "viewBox": "0 0 32 20",
                "aria-hidden": "true",
            },
            nsmap={None: SVG_NS},
        )
        etree.SubElement(svg, f"{{{SVG_NS}}}defs").append(marks)
        # As on a face, the filter draws the marks over the shape that it marks.
        for paint in ({}, {"filter": f"url(#dv-legend-{mark})"}):
            etree.SubElement(
                svg,
                f"{{{SVG_NS}}}rect",
                {
                    "x": "8",
                    "y": "5",
                    "width": "16",
                    "height": "10",
                    "fill": "#6c757d",
                    **paint,
                },
            )
        items.append((label, mark_safe(etree.tostring(svg, encoding="unicode"))))
    return tuple(items)
