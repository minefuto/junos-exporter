# junos-exporter

![PyPI - Python Version](https://img.shields.io/pypi/pyversions/junos-exporter)
![PyPI](https://img.shields.io/pypi/v/junos-exporter)
![GitHub](https://img.shields.io/github/license/minefuto/junos-exporter)

## Overview

This exporter turns Junos device information into Prometheus metrics. It collects NETCONF RPC replies and parses them with [pygxml](https://github.com/minefuto/pygxml), a streaming XML parser with gjson-style path queries. Everything about a metric -- which RPC to send, how to read records out of the reply, and how to expose them -- is declared in `config.yml`, so adding a metric never requires writing code.

To allow `junos-exporter` connectivity via NETCONF over SSH, ensure the following configuration is applied to your Junos devices.
```
set system service netconf ssh
```

> **Note**: 0.3.0 introduces the following breaking changes from 0.2.1.
> - Remove the `credential` parameter of `/probe` and `/query`. Set `credential` in a module and select it with the `module` parameter instead. A `credential` parameter that is still sent is ignored without an error, so the credential of the module is used.
> - `credential` is required in every module. Add it to the `modules` in your `config.yml`, otherwise the exporter does not start.

> **Note**: 0.2.0 introduces the following breaking changes from 0.1.0.
> - Remove `general.ssh_config` and stop reading `~/.ssh/config`; use `proxy_jump` in `credentials` to reach devices via a jump host.
> - Change `junos_up` to report whether the scrape completed, and add `junos_rpc_success` for each probe. An unreachable device or a timeout now returns HTTP 200 with `junos_up 0` instead of HTTP 500/504.
> - Remove the `/debug` endpoint.

> **Note**: 0.1.0 introduces the following breaking changes from 0.0.12.
> - Change the parser from PyEZ Tables and Views to [pygxml](https://github.com/minefuto/pygxml).
> - Change the `config.yml` format.
> - Change the scrape endpoint from `/metrics` to `/probe`.

## Installation

```shell
pip install junos-exporter
```

## Usage

1. Write your `config.yml`

   The exporter always loads the [bundled `config.yml`](junos_exporter/config.yml) first, which already defines 26 probes, 29 queries and the `default` module. Your own `config.yml` is layered on top of it, so it only needs to carry what you want to change -- usually just the credentials.

   ```sh
   mkdir -p ~/.junos-exporter && cat > ~/.junos-exporter/config.yml <<'EOF'
   credentials:
     default:
       username: admin      # Junos device login username
       password: admin@123  # Junos device login password
   EOF
   ```

   The exporter looks for `./config.yml` first, then `~/.junos-exporter/config.yml`, and layers the first one it finds.

2. Configure the `config.yml`

   Anything under `general` is overridden key by key, while `credentials`, `modules`, `probes` and `queries` are overridden by the names directly under them -- a name that already exists in the bundled config is replaced whole.

   ```yaml
   general:
     prefix: junos          # Prefix prepended to all exported metric names
     timeout: 60            # Total timeout of a request, from its arrival to the end of data collection
     timeout_socket: 15     # Timeout for establishing the initial NETCONF SSH connection (TCP connect and authentication)
     timeout_forward: 1     # Timeout for connecting to another exporter in the cluster
     probe_cache_ttl: 0     # Seconds to keep a /probe result, 0 to disable
     query_rate_limit: 0    # Max /query requests per minute for each target, 0 to disable

   credentials:
     default:
       username: admin      # Junos device login username
       password: admin@123  # Junos device login password
   ```

   To customize a probe, copy just that probe from the [bundled `config.yml`](junos_exporter/config.yml) into yours and edit it. Probes you do not copy keep following the bundled definitions as they are updated.

3. Configure the Prometheus

   ```yaml
   scrape_configs:
     - job_name: "junos-exporter"
       metrics_path: /probe
       static_configs:
         - targets:
             - "192.168.1.1"  # Target device
             - "192.168.1.2,192.168.1.3"  # Multiple Target device such as dual RE
       relabel_configs:
         - source_labels: [__address__]
           target_label: __param_target
         - source_labels: [__param_target]
           regex: '^([^,]+).*'
           replacement: '$1'
           target_label: instance
         - target_label: __address__
           replacement: 127.0.0.1:9326
   ```
   When multiple targets are provided in a comma-separated list, if the first target is unreachable, it proceeds to the next one in the sequence.

4. Run the exporter

   ```sh
   junos-exporter
   ```

   For Docker users, use the following command
   ```sh
   docker run -d \
     -p 9326:9326 \
     -v /path/to/config.yml:/app/config.yml \
     ghcr.io/minefuto/junos-exporter
   ```

## CLI Options

The `junos-exporter` is powered by the uvicorn ASGI server. You can customize the server's behavior using the following command-line options.

```
usage: junos-exporter [-h] [--cluster-self CLUSTER_SELF] [--host HOST] [--log-level {critical,error,warning,info,debug,trace}]
                      [--no-access-log] [--port PORT] [--reload] [--root-path ROOT_PATH] [--version]
                      [--workers WORKERS]

options:
  -h, --help            Show this help message and exit
  --cluster-self        URL of this exporter in cluster.peers of the config
  --host HOST           Listen address [default: 0.0.0.0]
  --log-level           Log level [default: info]
  --no-access-log       Disable access log
  --port PORT           Listen port [default: 9326]
  --reload              Enable auto reload
  --root-path ROOT_PATH 
                        Root path [default: ""]
  --version             Show version number and exit
  --workers WORKERS     Number of worker processes [default: 1]
```

## Caching and clustering

Two or more exporters can form a cluster, so that they are redundant without multiplying the load on the devices. Each target is assigned to one exporter by hashing its first host, and the others forward `/probe` and `/query` to it. If that exporter is down or cannot reach the target, the next one takes over.

List every exporter in `cluster.peers`, with the same content on all of them, and tell each one which entry it is.

```yaml
general:
  probe_cache_ttl: 50   # must be shorter than the scrape_interval of Prometheus
cluster:
  peers:
    - http://exporter1:9326
    - http://exporter2:9326
```

```sh
junos-exporter --cluster-self http://exporter1:9326
```

- Concurrent `/probe` requests for the same target and module share one scrape, and its result is reused until `probe_cache_ttl` seconds after the scrape **started**. Failures such as an authentication error are cached too, except when the target is unreachable.
- `/query` is never cached.
- `query_rate_limit` limits `/query` requests per target across the cluster. Requests over the limit get a 429 with `Retry-After`. The counts are not carried over when another exporter takes over.
- `probe_cache_ttl` and `query_rate_limit` also work on a single exporter without `cluster`.
- None of them can be combined with `--workers` of 2 or more.
- `timeout` covers the whole request, including forwarding and connecting. Set it longer than `timeout_socket` x number of exporters x number of comma-separated hosts in the target, otherwise the remaining hosts and exporters are not tried when a device does not respond.
- Set `scrape_timeout` of Prometheus slightly longer than `timeout`. Otherwise a device that is down shows up as `up == 0` instead of `junos_up == 0`.
- Keep `timeout_forward` short, because every exporter that is down uses up to that much of `timeout`.
- Requests between exporters are not authenticated, just like the endpoints themselves.

## Credentials

This exporter allows you to configure specific authentication methods for each Junos device. Define a profile in the `credentials` section of your `config.yml`, set its name in `credential` of a module, and select the module with the `module` parameter of `/probe` and `/query`.  
e.g. http://localhost:9326/probe?module=vjunos&target=192.168.10.12
```yaml
credentials:
  default: # password authentication
    username: admin
    password: admin@123

  vjunos: # public key authentication
    username: admin
    private_key: ~/.ssh/id_rsa
    private_key_passphrase: admin@123 # option

  via_bastion: # through a jump host
    username: admin
    password: admin@123
    proxy_jump:
      host: bastion.example.com
      port: 22            # option
      credential: bastion # credential used to log in to the jump host

  bastion:
    username: jump
    private_key: ~/.ssh/id_rsa

modules:
  vjunos:
    credential: vjunos # required
    probes:
      - bgp_status
    queries:
      - bgp_status
```

In your Prometheus configuration, setting `__param_module` to `vjunos` ensures the module and its credential are used.
If the `module` parameter is omitted, the `default` module will be used.
```yaml
scrape_configs:
  - job_name: "junos-exporter"
    metrics_path: /probe
    static_configs:
      - targets:
          - "192.168.1.1"  # Target device using the "default" module
      - targets:
          - "192.168.1.2"  # Target device using the "vjunos" module
        labels:
          __param_module: "vjunos"
    relabel_configs:
      - source_labels: [__address__]
        target_label: __param_target
      - source_labels: [__param_target]
        target_label: instance
      - target_label: __address__
        replacement: 127.0.0.1:9326
```

## Metrics

### Scrape status

Every scrape exposes two status metrics next to the collected ones.

```
# HELP junos_up Target was reachable and the scrape completed
# TYPE junos_up gauge
junos_up{} 1

# HELP junos_rpc_success RPC for the probe succeeded
# TYPE junos_rpc_success gauge
junos_rpc_success{probe="vrrp_status"} 1
```

They split the two kinds of failure apart, so an alert points at the right side:

- `up == 0` -- the exporter is at fault: an undefined `module`, a reply it cannot interpret, or a probe definition that fails to parse. The exporter answers with HTTP 500 and Prometheus records the scrape as failed
- `junos_up == 0` -- the device is at fault: unreachable, or the connection died before the scrape finished. No `junos_rpc_success` is exposed in this case
- `junos_rpc_success == 0` -- the device gave no usable answer to that one RPC: an `rpc-error`, which also happens when a platform does not support it, or a reply the exporter could not read back. The rest of the scrape is unaffected, and the exporter log reports the reason

### Selecting a module

This exporter allows you to configure which credential is used and which metrics are scraped for each Junos device.
To use a specific profile defined in the `modules` section of your `config.yml`, add the module query parameter to the scrape URL.  
e.g. http://localhost:9326/probe?module=router&target=192.168.10.12

In your Prometheus configuration, setting `__param_module` to `router` ensures the corresponding modules are used.
If the `module` parameter is omitted, the `default` profile will be used.

### Bundled probes

The bundled [`config.yml`](junos_exporter/config.yml) defines 25 probes covering alarms, chassis, interfaces, LLDP/LACP, routing, ARP, OSPF, BGP, VRRP, BFD, LDP, RSVP and MPLS LSPs -- all of them in the `default` module. They are always loaded, so your own `config.yml` only needs to list the ones you want to change.

| probe | rpc | command |
| --- | --- | --- |
| `system_alarm_status` | `get-system-alarm-information` | `show system alarms` |
| `chassis_alarm_status` | `get-alarm-information` | `show chassis alarms` |
| `fpc_status` | `get-fpc-information` | `show chassis fpc` |
| `hardware_status` | `get-chassis-inventory` | `show chassis hardware` |
| `environment_status` | `get-environment-information` | `show chassis environment` |
| `control_board_status` | `get-environment-cb-information` | `show chassis environment cb` |
| `routing_engine_status` | `get-route-engine-information` | `show chassis routing-engine` |
| `storage_status` | `get-system-storage` | `show system storage` |
| `physical_interface_status` | `get-interface-information` | `show interfaces extensive` |
| `logical_interface_status` | `get-interface-information` | `show interfaces detail` |
| `interface_optic_status` | `get-interface-optics-diagnostics-information` | `show interfaces diagnostics optics` |
| `lldp_status` | `get-lldp-neighbors-information` | `show lldp neighbors` |
| `lacp_status` | `get-lacp-interface-information` | `show lacp interfaces` |
| `route_summary_status` | `get-route-summary-information` | `show route summary` |
| `arp_status` | `get-arp-table-information` | `show arp expiration-time` |
| `ospf_interface_status` | `get-ospf-interface-information` | `show ospf interface detail` |
| `ospf_neighbor_status` | `get-ospf-neighbor-information` | `show ospf neighbor extensive` |
| `bgp_status` | `get-bgp-summary-information` | `show bgp summary` |
| `bgp_route_status` | `get-bgp-summary-information` | `show bgp summary` |
| `vrrp_status` | `get-vrrp-information` | `show vrrp extensive` |
| `bfd_status` | `get-bfd-session-information` | `show bfd session` |
| `ldp_neighbor_status` | `get-ldp-neighbor-information` | `show ldp neighbor detail` |
| `rsvp_interface_status` | `get-rsvp-interface-information` | `show rsvp interface` |
| `rsvp_neighbor_status` | `get-rsvp-neighbor-information` | `show rsvp neighbor detail` |
| `mpls_lsp_status` | `get-mpls-lsp-information` | `show mpls lsp ingress detail` |
| `mpls_lsp_path_status` | `get-mpls-lsp-information` | `show mpls lsp ingress detail` |


### Defining a probe

A probe is one RPC plus the rules for reading its reply. The reply XML is scanned into **records** (a flat `path -> value` mapping), and each record becomes one metric sample.

Records are cut out of the reply like this:

- Each element matching `container` is a starting point, and `item` marks where a record **begins**. Junos often emits records without a wrapping element, so a record is not necessarily the subtree of the `item` element.
- Every `path` written in `metrics` and `labels` is looked up in three places and the **first hit wins**: **(a)** inside the `item` element, **(b)** among the siblings that follow it, up to the next `item`, **(c)** among the ancestor's children that appeared before that `item` -- which is how a parent's values are inherited by its records.
- A path that resolves nowhere is simply left out of the record, and the metric or label using it is not exposed for that record.

For example, `show vrrp extensive` returns each VR as a `vrrp-vlan` element followed by loose siblings, and the second VR reports its mode under `active-inherit` instead: 

```xml
<vrrp-information>
  <vrrp-interface>
    <vrrp-vlan>
      <physical-interface>xe-0/0/0</physical-interface>
      <unit>1</unit>
    </vrrp-vlan>
    <interface-state>up</interface-state>
    <group>10</group>
    <vrrp-state>master</vrrp-state>
    <vrrp-mode>active</vrrp-mode>
    <vrrp-vlan>
      <physical-interface>xe-0/0/0</physical-interface>
      <unit>2</unit>
    </vrrp-vlan>
    <interface-state>up</interface-state>
    <group>20</group>
    <vrrp-state>master</vrrp-state>
    <active-inherit>
      <vrrp-mode>inherit</vrrp-mode>
    </active-inherit>
  </vrrp-interface>
</vrrp-information>
```

The bundled `vrrp_status` probe reads it as follows. `physical-interface` and `unit` are found by rule (a), the rest by rule (b), and the `mode` label lists two paths so that the second record falls back to the nested one.

```yaml
probes:
  vrrp_status:
    rpc: get-vrrp-information
    args:
      extensive: True
    container: vrrp-interface
    item: vrrp-vlan
    metrics:
      - name: vrrp_state
        path: vrrp-state
        type: gauge
        help: "VR State of show vrrp extensive(master: 5, backup: 4, transition: 3, bringup: 2, init: 1, idle: 0)"
        value_transform:
          "master": 5
          "backup": 4
          "transition": 3
          "bringup": 2
          "init": 1
          "idle": 0
    labels:
      - name: interface
        path: physical-interface
      - name: unit
        path: unit
      - name: mode
        path:
          - vrrp-mode
          - active-inherit.vrrp-mode
      - name: group
        path: group
```

Which is exposed as:

```
# HELP junos_vrrp_state VR State of show vrrp extensive(master: 5, backup: 4, transition: 3, bringup: 2, init: 1, idle: 0)
# TYPE junos_vrrp_state gauge
junos_vrrp_state{interface="xe-0/0/0",unit="1",mode="active",group="10"} 5.0
junos_vrrp_state{interface="xe-0/0/0",unit="2",mode="inherit",group="20"} 5.0
```

#### probes

| key | type | default | description |
| --- | --- | --- | --- |
| `rpc` | str | required | RPC name, sent as `<rpc-name format="xml-minified">` |
| `args` | dict | `{}` | RPC arguments. `_` in a key becomes `-`. A value of `true` emits an empty element, anything else emits `<key>value</key>` |
| `container` | str | `""` | Path to the parent of the records, `.` separated and relative to the child level of the reply root. Every match is used |
| `item` | str \| list[str] | required | Element name that begins a record |
| `recursive` | bool | `false` | Also look for `item` further down the tree, for replies nested to an arbitrary depth such as `show chassis hardware` |
| `metrics` | list | `[]` | Metric definitions, see below |
| `labels` | list | `[]` | Label definitions applied to every metric of the probe, see below |

#### paths

Both `metrics` and `labels` read their value through a `path` relative to the record, which takes one of these forms:

```yaml
      - name: peer_state
        path: peer-state                        # child element
      - name: input_bytes
        path: traffic-statistics.input-bytes    # nested element
      - name: config_flags
        path: if-config-flags.@flag             # attribute
      - name: mode
        path:                                   # first path that resolves wins
          - vrrp-mode
          - active-inherit.vrrp-mode
      - name: iff_up
        path: if-config-flags.iff-up            # presence instead of value
        exists: True
      - name: lsp
        path: ^name                             # inherited from ancestors only
```

A path prefixed with `^` skips (a) and (b) and is looked up only in (c). Use it when the `item` element has a child of the same name as the parent's, e.g. `mpls-lsp-path` carrying its own `name` under `mpls-lsp`.

A path with `exists: True` yields the string `"true"` or `"false"` rather than the element value, so it always resolves. It cannot be combined with a list of paths.

#### metrics

| key | type | default | description |
| --- | --- | --- | --- |
| `name` | str | required | Exposed as `<prefix>_<name>`, with `_total` appended when `type` is `counter` |
| `path` | str \| list[str] | required unless `value` | Path to the value, see above |
| `value` | float | required unless `path` | Constant to expose instead of reading the reply |
| `exists` | bool | `false` | Expose whether `path` resolved, as `"true"` or `"false"` |
| `type` | str | `untyped` | `untyped`, `counter` or `gauge` |
| `help` | str | `""` | Text of the HELP line |
| `regex` | str | none | Applied to the value. Capture group 1 is used if present, otherwise the whole match. A value that does not match is dropped |
| `value_transform` | dict | none | Maps a string value to a number. The `_` key sets a default, otherwise an unlisted value becomes `NaN` |
| `to_unixtime` | bool | `false` | Reads the value as `YYYY-MM-DD HH:MM:SS`, `<w>w<d>d HH:MM:SS`, `<d>d HH:MM:SS` or `HH:MM:SS` and converts it to unix time in seconds. Anything else becomes `0` |

#### labels

| key | type | default | description |
| --- | --- | --- | --- |
| `name` | str | required | Label name |
| `path` | str \| list[str] | required | Path to the label value, see above |
| `exists` | bool | `false` | Expose whether `path` resolved, as `"true"` or `"false"` |
| `regex` | str | none | Applied to the label value. Capture group 1 is used, and the label is omitted when it does not match |

A label whose path is missing from the record is omitted. Splitting `xe-0/0/0.1` into a physical interface and a unit:

```yaml
    labels:
      - name: interface
        path: name
        regex: ([^\.]*).*
      - name: unit
        path: name
        regex: .*\.(\d+)
```

### Checking a probe definition

Get the RPC reply from the device itself to work out what to write.

```
# The RPC name to put in `rpc:`
show vrrp extensive | display xml rpc

# The reply XML, to work out container / item / path
show vrrp extensive | display xml
```

## Query

`/query` runs the RPCs defined under `queries` in the config and returns the extracted fields as JSON. RPC arguments declared in the definition can be overridden per request with `args[<name>]=<value>`. `params` renames an argument for requests (`{request name: args key}`); a renamed argument is accepted only by its new name.

```yaml
queries:
  physical_interface_status:
    rpc: get-interface-information
    args:
      extensive: True
      interface_name: null    # required in the request
    params:
      interface: interface_name
    item: physical-interface
    fields:
      - name: interface
        path: name
      - name: oper_status
        path: oper-status
```

```sh
curl -g 'localhost:9326/query?target=192.168.1.1&queries=physical_interface_status&args[interface]=xe-0/0/0'
```

```json
{
  "target": "192.168.1.1",
  "collected_at": "2026-10-05T12:34:56+09:00",
  "queries": {
    "physical_interface_status": [{"interface": "xe-0/0/0", "oper_status": "up"}]
  }
}
```

### Restricting queries

Only the queries listed in `queries` of the module can be requested. Select the module with the `module` parameter; if omitted, the `default` module is used. Requesting any other query returns a 400.

```yaml
modules:
  noc:
    credential: default
    queries:
      - bgp_status
      - ospf_neighbor_status
```

```sh
curl -g 'localhost:9326/query?target=192.168.1.1&module=noc&queries=bgp_status'
```

- The bundled `default` module lists all the bundled queries. A query you add has to be listed in a module before it can be requested.
- `probes` and `queries` of a module are both optional, and an omitted one means none. If your `config.yml` replaces `modules.default`, `credential` is required, and add `queries` to it to use `/query`.
- `module` is chosen by the client and is not authentication. To enforce a module, fix the parameter in a reverse proxy.

### Bundled queries

The bundled [`config.yml`](junos_exporter/config.yml) defines one query per bundled probe, with the same name, plus `route_status`, `bgp_advertised_route_status` and `bgp_received_route_status` (one record per route path), returning values as raw strings (e.g. `"Established"` instead of `5`). Field names follow the same naming rules as probe labels: the same value has the same name in every query and probe (`interface`, `unit`, `address`, `instance`, `state`, ...), and an arg has the same name as the field it filters, so a returned value can be passed straight to another query's `args`. `bgp_status` and `bgp_route_status` are read from `show bgp neighbor`, so they cover peers in every routing instance.

| query | args |
| --- | --- |
| `fpc_status`, `control_board_status`, `routing_engine_status` | `slot` |
| `physical_interface_status`, `logical_interface_status` | `interface` (default `[afgxe][et]-*`) |
| `interface_optics_status` | `interface` (default `[efgx][et]-*`) |
| `lacp_status`, `arp_status` | `interface` |
| `route_summary_status` | `table` |
| `route_status` (`show route extensive`) | `destination`, `table`, `protocol` |
| `bgp_advertised_route_status`, `bgp_received_route_status` | `address` (required), `table`, `destination` |
| `ospf_interface_status`, `ospf_neighbor_status`, `rsvp_interface_status` | `interface`, `instance` |
| `bgp_status`, `bgp_route_status`, `ldp_neighbor_status` | `address`, `instance` |
| `bfd_status` | `address` |
| `rsvp_neighbor_status` | `instance` |
| `mpls_lsp_status`, `mpls_lsp_path_status` | `name`, `regex`, `instance` |
| others | none |

Args without a default are optional. An arg applies to every requested query that declares it:

```sh
curl -g 'localhost:9326/query?target=192.168.1.1&queries=bgp_status,ospf_neighbor_status&args[instance]=VRF-A'
```

## License

MIT
