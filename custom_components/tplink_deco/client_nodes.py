"""Which Deco a client is on, and how that was read.

Plain Python with no Home Assistant imports, so it is easy to test.

A client is on the Deco whose own list held it in this read. When every
per-node query fails, the coordinator reads one list for the whole mesh and
files it under the main Deco's address; that list names no Deco, so it never
moves a client, which keeps the last Deco a per-node read gave it. Before this,
every client "moved" to the main Deco for as long as the fallback lasted.
Every reading carries its source:

- PER_NODE: that Deco's own list held the client in this read. `listed_by`
  names every Deco whose list held it; more than one means the router itself
  was of two minds, and the Deco kept is the last list's.
- GLOBAL_FALLBACK: the single list held the client. It names no Deco, so the
  one kept is the last a per-node read gave (none if there never was one).
- LAST_KNOWN: no list held the client in the latest read, or the tracker was
  restored at a start: the Deco is the last one known, not a reading.
"""

PER_NODE = "per_node"
GLOBAL_FALLBACK = "global_fallback"
LAST_KNOWN = "last_known"


def assign(responses, per_node, known):
    """Return {client_mac: (deco_mac, source, listed_by, client)} for one read.

    responses: [(deco_mac, [client, ...]), ...] as the coordinator collected them.
    per_node: True when each list is one Deco's own, False for the single list.
    known: {client_mac: deco_mac} from the read before.
    """
    assigned = {}
    for deco_mac, deco_clients in responses:
        for client in deco_clients:
            client_mac = client["mac"]
            if not per_node:
                assigned[client_mac] = (
                    known.get(client_mac),
                    GLOBAL_FALLBACK,
                    [],
                    client,
                )
                continue
            listed_by = assigned[client_mac][2] if client_mac in assigned else []
            assigned[client_mac] = (deco_mac, PER_NODE, listed_by + [deco_mac], client)
    return assigned
