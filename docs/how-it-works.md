# How It Works

To show a layout for a **Device Type**, create a **DeviceView** object (at *Device Views → Device Views → Add*) with either a [YAML layout](layout-yaml.md) or a deprecated [CSS layout](layout-css.md). A device type with active artwork needs no DeviceView (see [Activate a revision](artwork-bundles.md#activate-a-revision)).

When you visit a device of that type, the plugin:

1. Looks up the DeviceView for the device's type
2. Collects all interfaces, front ports, rear ports, console ports, and console-server ports from the device, including the ports of installed modules. It uses only the objects that you can view (see [Object permissions](#object-permissions))
3. Derives a `stylename` for each port (see below) and binds each layout element to the components with the same stylename (see [Shared stylenames](#shared-stylenames))
4. Finds the connection state of each port on the server
5. Renders the layout using the configured render mode (CSS Grid or SVG), with the port status colours

The Device View tab, the device page panel, the [rendered-layout API](rendered-layout-api.md) and the [artwork API](artwork-api.md) use one module (`netbox_device_view.components`) to find the components and their connection state. Layouts use steps 2 to 4. Artwork uses steps 2 and 4, but no stylename: each binding finds its component by the component type and the exact name (see [Activate a revision](artwork-bundles.md#activate-a-revision)). Thus a component that both the page and an API show has the same state on both. The page and the APIs do not always show the same components: in CSS mode, a virtual chassis member shows no front or rear ports (see [Shared stylenames](#shared-stylenames)), but the rendered-layout API draws them on their SVG faces.

A device type with an active artwork revision shows that artwork instead of its layout. Each member of a virtual chassis resolves alone: see [Virtual chassis](virtual-chassis.md). An activation goes through a [review](artwork-bundles.md#review-an-activation) of what it changes. See [Activate a revision](artwork-bundles.md#activate-a-revision). The artwork shows an installed module when a bay of the artwork maps to its module bay. The module shows with the active artwork of its module type. A module that has no usable artwork shows as a schematic. A bay drawn by artwork shows **not recorded** when you cannot view its module or its module bay. A schematic omits a module bay that you cannot view. A bay whose position or size is not a finite number shows no module. See [Module bays](artwork-bundles.md#module-bays) for the full rules. [Binding overrides](artwork-bundles.md#binding-overrides) change which components the connectors of the artwork bind to. An [instance pin](artwork-bundles.md#instance-pins) keeps one device or one installed module on a chosen revision.

---

## Port / Interface name → stylename

Each interface and port is mapped to a `stylename` used as the CSS grid-area name (and SVG `data-stylename` attribute). The derivation rules are:

| Interface name | Stylename |
|---|---|
| `GigabitEthernet0/0/1` | `gigabitethernet0-1` |
| `TenGigabitEthernet1/1/4` | `tengigabitethernet1-4` |
| `GigabitEthernet0/1` | `gigabitethernet-1` |
| `Management0` | `management-0` |
| `eth0` | `eth-0` |
| `enp3s0` | `enp3s0` |
| `enp4s0` | `enp4s0` |
| `enP2p1s0` | `enp2p1s0` |
| `enp3s0v1` | `enp3s0v1` |
| `ibp3s0` | `ibp3s0` |
| `eno1` | `eno1` |
| `ens4` | `ens4` |
| `1` (numeric only) | `p1` |

**Rules:**

- Names are lowercased
- Recognized predictable Linux interface names keep their complete name (including topology digits). Existing layouts using old abbreviated keys must update them to keep the corresponding ports bound; for example, change `eno-1` to `eno1` for `eno1`, and `ens-4` to `ens4` for `ens4`. Update YAML element keys or CSS grid-area names as appropriate.
- For the 3-part Cisco format `Type{dev}/{module}/{port}`, stylename is `type{module}-{port}`
- For the 2-part format `Type{dev}/{port}`, stylename is `type-{port}`
- All other names: non-alphanumeric/dot characters replaced with `-`
- Front, rear, console and console-server ports always use the replacement rule for other names: `ttyS1` becomes `ttys1`, and `Async0/1/0` becomes `async0-1-0`
- Purely numeric stylenames are prefixed with `p`
- Virtual and LAG interfaces are skipped

### Shared stylenames

Two components that can bind on one face can derive the same stylename, for example an interface `Console` and a console port `Console`. The plugin does not select one of them:

- The element shows a neutral, dashed cell. It links to no component.
- Its details list each component with a link.
- The [rendered-layout API](rendered-layout-api.md#ambiguous-elements) gives no hotspot for the element. It lists the element in the panel's `ambiguous` array, with a `candidates` list.

A front port binds only on the front face, and a rear port only on the rear face. Thus the front port `Port 1` and the rear port `Port 1` of a patch panel share the stylename `port-1`, but they do not compete for one element when the layout has separate `front` and `rear` views. A layout with only a `rear` view draws the rear face; any other layout with one view draws the front face.

In CSS mode, a device outside a virtual chassis shows its front ports and rear ports in separate **Front** and **Rear** grids. A virtual chassis member shows no front or rear ports in CSS mode, because one grid per member cannot hold both faces.

---

### Port details

Each port of the panel has details: the component, its module, enabled or disabled, the cable and its status, marked connected, the path state and the peers, each with a link, and a link to the trace. The details show only the objects that you can view.

- Turn on **Show details on click** above the panels. While it is on, a click or a tap on a port opens its details instead of the component.
- Focus a port with the keyboard and press **Space**. **Enter** opens the component, or its details while **Show details on click** is on.
- A click on a port with a shared stylename opens its details, because the port links to no component.

In an SVG layout, a key that no component has is an empty dotted outline. Its details say that no component has the key.

## Render modes

A DeviceView has a **Render Mode** field:

| Mode | Description |
|---|---|
| `svg` (default) | SVG renderer: draws the YAML layout as a scalable `<svg>` element. A device view without a YAML layout shows its CSS layout |
| `css` (deprecated) | CSS Grid renderer: works with YAML and CSS layouts |

CSS mode and CSS layouts are deprecated and will be removed in a future major version. Device views that you saved before SVG became the default keep their render mode. See [Move to SVG](svg-renderer.md#move-to-svg).

See [SVG Renderer](svg-renderer.md) for full details on SVG mode.

---

## Find device views

The Device Views list (*Device Views → Device Views*) has a quick search and a **Filters** tab. The quick search finds the device views whose device type model or manufacturer name contains the text.

The REST API (`GET /api/plugins/device_view/device-view/`) takes the same filters:

| Parameter | Filters by |
|---|---|
| `q` | device type model or manufacturer name (contains, case-insensitive) |
| `device_type_id`, `device_type` | device type ID or slug |
| `manufacturer_id`, `manufacturer` | manufacturer ID or slug |
| `id`, `tag` | device view ID or tag slug |

---

## Object permissions

The Device View tab and the device page panel show only the objects that you can view. NetBox object permissions and their constraints apply to each object:

- The Device View tab of a device that you cannot view is not found (`404`).
- A virtual chassis member that you cannot view has no panel and no label, and it does not give the other members a view. The panel title shows the virtual chassis name only when you can view the virtual chassis.
- A DeviceView that you cannot view counts as missing. A device type with active artwork shows the tab without a DeviceView. The device page has no Device View tab only when no member that you can view has active artwork or a DeviceView that you can view. A device outside a virtual chassis is its only member.
- A port that you cannot view is not in a layout panel. In artwork, the connector of that port stays, but it has no link to the component, no component tooltip and no cable outline. A peer that you cannot view is not in the port's details.
- A cable that you cannot view counts as no cable: it gives no cable colour, and the port shows the state of a port without a cable. A peer that you can view is still in the details.
- A module that you cannot view does not select a module variant, and its ports are not in the panel.

The tab needs the **view** permission on the device. A layout also needs the **view** permission on **Device View**. The [rendered-layout API](rendered-layout-api.md#object-permissions) uses the same rule. Active artwork needs no permission of its own.
