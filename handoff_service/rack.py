"""Simulated exhibition page-rack domain built on the provenance core.

The core service decides whether a component/interface/capability is entrusted
on the currently connected path.  This module adds the physical layer on top:

* a *rack* (展页架) turns pages through a shared *linkage* (连杆);
* the device desk issues an itinerary (安全行程/移动凭) from device-side
  evidence only: connected path, valid knob witness/seal, reader-head working
  condition, rack lock and the component's move policy;
* a valid itinerary is not itself permission to move.  ``rack_advance``
  re-validates the evidence and then inspects the *actual* linkage occupancy
  (duty-window reservation, tour stop promise, exhibition block).  When the
  linkage cannot move, a concrete to-do is recorded instead of silently
  dropping the request.

Only synthetic blocks, linkage positions and device receipts drive the
decisions; nothing here trusts a request merely because its knob was once
witnessed.
"""

from __future__ import annotations

import copy
from typing import Any, Callable

from .core import JSONDict, HandOffError, _audit, _find_seal, _next_id, now_iso

RACK_EXTENSION_KEYS = (
    "linkages",
    "racks",
    "reader_head",
    "attendance",
    "reservations",
    "handoff_records",
    "tour_commitments",
    "exhibitions",
    "itineraries",
    "todos",
    "late_returns",
)

OCCUPANCY_TODO_KINDS = {
    "linkage_occupied_by_reservation",
    "linkage_held_for_tour_stop",
    "linkage_held_by_exhibition_other_owner",
    "rack_at_last_page",
    "ticket_evidence_stale",
}


def ensure_extensions(state: JSONDict) -> None:
    """Add rack-domain keys to state written by older versions of the service."""
    state.setdefault(
        "linkages",
        {},
    )
    state.setdefault("racks", {})
    state.setdefault(
        "reader_head",
        {"interface": "J2", "status": "idle", "engaged_order": None, "engaged_since_seq": None},
    )
    state.setdefault("attendance", {})
    state.setdefault("reservations", {})
    state.setdefault("handoff_records", [])
    state.setdefault("tour_commitments", {})
    state.setdefault("exhibitions", {})
    state.setdefault("itineraries", {})
    state.setdefault("todos", [])
    state.setdefault("late_returns", [])


# --------------------------------------------------------------------------- #
# Look-up helpers
# --------------------------------------------------------------------------- #


def _require_linkage(state: JSONDict, linkage_id: str) -> JSONDict:
    linkage = state["linkages"].get(linkage_id)
    if not linkage:
        raise HandOffError("unknown_linkage", f"linkage {linkage_id} is not registered")
    return linkage


def _require_rack(state: JSONDict, rack_id: str) -> JSONDict:
    rack = state["racks"].get(rack_id)
    if not rack:
        raise HandOffError("unknown_rack", f"rack {rack_id} is not registered")
    return rack


def _rack_for_linkage(state: JSONDict, linkage_id: str) -> JSONDict | None:
    return next((r for r in state["racks"].values() if r.get("linkage_id") == linkage_id), None)


def _linkage_for_rack(state: JSONDict, rack: JSONDict) -> JSONDict:
    return _require_linkage(state, rack["linkage_id"])


def _set_holder(state: JSONDict, linkage: JSONDict, holder: JSONDict | None) -> None:
    linkage["holder"] = copy.deepcopy(holder) if holder else None
    linkage["status"] = "held" if holder else "free"


def _resolve_open_occupancy_todos(state: JSONDict, linkage_id: str, note: str, at: str | None = None) -> list[str]:
    resolved: list[str] = []
    for todo in state["todos"]:
        if todo.get("status") != "open":
            continue
        if todo.get("linkage") != linkage_id:
            continue
        if todo.get("kind") not in OCCUPANCY_TODO_KINDS:
            continue
        todo["status"] = "resolved"
        todo["resolved_seq"] = state["seq"] + 1
        todo["resolution_note"] = note
        resolved.append(todo["id"])
    if resolved:
        _audit(state, "occupancy_todos_resolved", {"linkage": linkage_id, "todo_ids": resolved}, at)
    return resolved


# --------------------------------------------------------------------------- #
# Device-side evidence (reuses the core's seal/witness/bus evidence chain)
# --------------------------------------------------------------------------- #


def _knob_device_check(state: JSONDict, rack: JSONDict, interface: str) -> tuple[JSONDict, list[str]]:
    reasons: list[str] = []
    evidence: JSONDict = {"path": "original", "interface": interface, "capability": "turn_page"}

    if not state["bus"].get("original_connected"):
        reasons.append("original_bus_disconnected")
    port = state["ports"].get(interface)
    if not port or not port.get("installed_component"):
        reasons.append("no_installed_component")
        return evidence, reasons

    component = port["installed_component"]
    evidence["component"] = component
    evidence["circuit"] = port.get("circuit")
    if port.get("frozen"):
        reasons.append(f"interface_frozen:{port.get('freeze_reason') or 'policy'}")

    witness = port.get("witness") or {}
    if not witness.get("ok"):
        reasons.append(witness.get("reason") or "interface_not_witnessed")
    else:
        seal = _find_seal(state, witness["reported_serial"], interface, "turn_page")
        if not seal:
            reasons.append("custodian_seal_no_longer_active")
        else:
            evidence.update(
                {
                    "reported_serial": witness["reported_serial"],
                    "witness_seq": witness.get("seq"),
                    "seal_id": seal["id"],
                    "circuit": seal.get("circuit") or port.get("circuit"),
                }
            )

    policy = state["components"].get(component, {}).get("move_policy")
    evidence["move_policy"] = policy
    if policy == "stationary_only":
        reasons.append("component_policy_stationary_only_block_must_not_be_moved")

    head = state.get("reader_head", {})
    evidence["reader_head_status"] = head.get("status", "idle")
    if head.get("status") == "engaged":
        reasons.append(f"reader_head_engaged_on_order:{head.get('engaged_order')}")

    evidence["rack_locked"] = bool(rack.get("locked"))
    if rack.get("locked"):
        reasons.append("rack_locked_in_position")

    return evidence, reasons


def _evidence_fingerprint(evidence: JSONDict, state: JSONDict, rack: JSONDict) -> tuple:
    return (
        evidence.get("component"),
        evidence.get("seal_id"),
        evidence.get("witness_seq"),
        evidence.get("circuit"),
        evidence.get("move_policy"),
        evidence.get("reader_head_status"),
        state["bus"].get("original_connected"),
        bool(rack.get("locked")),
    )


# --------------------------------------------------------------------------- #
# Registration and device-desk commands
# --------------------------------------------------------------------------- #


def cmd_linkage_register(state: JSONDict, args: JSONDict) -> JSONDict:
    ensure_extensions(state)
    linkage_id = args["id"]
    if linkage_id in state["linkages"]:
        raise HandOffError("linkage_exists", f"linkage {linkage_id} already exists")
    linkage = {
        "id": linkage_id,
        "name": args.get("name", linkage_id),
        "status": "free",
        "holder": None,
        "created_seq": state["seq"] + 1,
    }
    state["linkages"][linkage_id] = linkage
    ev = _audit(state, "linkage_registered", {"linkage": linkage_id}, args.get("at"))
    linkage["created_seq"] = ev["seq"]
    return {"linkage": copy.deepcopy(linkage), "seq": ev["seq"]}


def cmd_rack_register(state: JSONDict, args: JSONDict) -> JSONDict:
    ensure_extensions(state)
    rack_id = args["id"]
    if rack_id in state["racks"]:
        raise HandOffError("rack_exists", f"rack {rack_id} already exists")
    linkage_id = args["linkage"]
    _require_linkage(state, linkage_id)
    rack = {
        "id": rack_id,
        "linkage_id": linkage_id,
        "page": int(args.get("page", 1)),
        "max_page": int(args.get("max_page", 8)),
        "locked": bool(args.get("locked", False)),
        "fixture_id": args.get("fixture"),
        "page_log": [],
        "created_seq": state["seq"] + 1,
    }
    state["racks"][rack_id] = rack
    ev = _audit(state, "rack_registered", {"rack": rack_id, "linkage": linkage_id}, args.get("at"))
    rack["created_seq"] = ev["seq"]
    return {"rack": copy.deepcopy(rack), "seq": ev["seq"]}


def cmd_rack_lock(state: JSONDict, args: JSONDict) -> JSONDict:
    ensure_extensions(state)
    rack = _require_rack(state, args["rack"])
    rack["locked"] = bool(args.get("locked", True))
    ev = _audit(
        state,
        "rack_lock_changed",
        {"rack": rack["id"], "locked": rack["locked"], "page": rack["page"]},
        args.get("at"),
    )
    return {"rack": copy.deepcopy(rack), "seq": ev["seq"]}


def cmd_component_move_policy(state: JSONDict, args: JSONDict) -> JSONDict:
    ensure_extensions(state)
    component_id = args["component"]
    component = state["components"].get(component_id)
    if not component:
        raise HandOffError("unknown_component", f"component {component_id} is not registered")
    policy = args.get("policy", "movable")
    if policy not in {"movable", "stationary_only"}:
        raise HandOffError("unknown_move_policy", "policy must be movable or stationary_only")
    component["move_policy"] = policy
    ev = _audit(state, "component_move_policy_set", {"component": component_id, "policy": policy}, args.get("at"))
    return {"component": component_id, "move_policy": policy, "seq": ev["seq"]}


def cmd_reader_attendance(state: JSONDict, args: JSONDict) -> JSONDict:
    ensure_extensions(state)
    reader = args["reader"]
    record = {
        "reader": reader,
        "present": bool(args.get("present", True)),
        "at": args.get("at") or now_iso(),
        "seq": state["seq"] + 1,
    }
    state["attendance"][reader] = record
    ev = _audit(state, "reader_attendance_recorded", record, args.get("at"))
    record["seq"] = ev["seq"]
    return {"attendance": copy.deepcopy(record), "seq": ev["seq"]}


def cmd_reader_engage(state: JSONDict, args: JSONDict) -> JSONDict:
    ensure_extensions(state)
    head = state["reader_head"]
    if head.get("status") == "engaged" and not args.get("force"):
        raise HandOffError(
            "reader_head_already_engaged",
            f"reader head is engaged on {head.get('engaged_order')}; release it first",
        )
    head["status"] = "engaged"
    head["engaged_order"] = args.get("order")
    head["engaged_since_seq"] = state["seq"] + 1
    ev = _audit(state, "reader_head_engaged", {"order": head["engaged_order"]}, args.get("at"))
    head["engaged_since_seq"] = ev["seq"]
    return {"reader_head": copy.deepcopy(head), "seq": ev["seq"]}


def cmd_reader_release(state: JSONDict, args: JSONDict) -> JSONDict:
    ensure_extensions(state)
    head = state["reader_head"]
    previous = head.get("engaged_order")
    head["status"] = "idle"
    head["engaged_order"] = None
    head["engaged_since_seq"] = None
    ev = _audit(state, "reader_head_released", {"previous_order": previous}, args.get("at"))
    return {"reader_head": copy.deepcopy(head), "seq": ev["seq"]}


# --------------------------------------------------------------------------- #
# Duty window: reservations, attendance-grained linkage holds, tour promises
# --------------------------------------------------------------------------- #


def cmd_reservation_create(state: JSONDict, args: JSONDict) -> JSONDict:
    ensure_extensions(state)
    reservation_id = args["id"]
    if reservation_id in state["reservations"]:
        raise HandOffError("reservation_exists", f"reservation {reservation_id} already exists")
    reader = args["reader"]
    attendance = state["attendance"].get(reader)
    if not attendance or not attendance.get("present"):
        raise HandOffError(
            "reader_not_on_duty",
            f"reader {reader} has no present attendance record; a linkage reservation needs a checked-in reader",
        )
    linkage = _require_linkage(state, args["linkage"])
    reservation = {
        "id": reservation_id,
        "reader": reader,
        "linkage": linkage["id"],
        "intended_page": int(args["page"]) if args.get("page") is not None else None,
        "title": args.get("title"),
        "status": "planned",
        "late": False,
        "created_seq": state["seq"] + 1,
        "occupied_seq": None,
        "returned_seq": None,
    }
    state["reservations"][reservation_id] = reservation
    ev = _audit(state, "reservation_created", {"reservation": reservation_id, "reader": reader}, args.get("at"))
    reservation["created_seq"] = ev["seq"]
    return {"reservation": copy.deepcopy(reservation), "seq": ev["seq"]}


def cmd_reservation_occupy(state: JSONDict, args: JSONDict) -> JSONDict:
    ensure_extensions(state)
    reservation = state["reservations"].get(args["reservation"])
    if not reservation:
        raise HandOffError("unknown_reservation", f"reservation {args['reservation']} is not registered")
    reader = reservation["reader"]
    attendance = state["attendance"].get(reader)
    if not attendance or not attendance.get("present"):
        raise HandOffError("reader_not_on_duty", f"reader {reader} is not actually present to hold the linkage")
    linkage = _require_linkage(state, reservation["linkage"])
    holder = linkage.get("holder")
    if holder and not (holder.get("kind") == "reservation" and holder.get("id") == reservation["id"]):
        raise HandOffError(
            "linkage_occupied",
            f"linkage {linkage['id']} is held by {holder.get('kind')} {holder.get('id')}",
            {"holder": holder},
        )
    _set_holder(
        state,
        linkage,
        {"kind": "reservation", "id": reservation["id"], "reader": reader},
    )
    reservation["status"] = "occupying"
    ev = _audit(
        state,
        "linkage_occupied_by_reservation",
        {"reservation": reservation["id"], "linkage": linkage["id"], "reader": reader},
        args.get("at"),
    )
    reservation["occupied_seq"] = ev["seq"]
    return {"linkage": copy.deepcopy(linkage), "reservation": copy.deepcopy(reservation), "seq": ev["seq"]}


def cmd_reservation_release(state: JSONDict, args: JSONDict) -> JSONDict:
    ensure_extensions(state)
    reservation = state["reservations"].get(args["reservation"])
    if not reservation:
        raise HandOffError("unknown_reservation", f"reservation {args['reservation']} is not registered")
    linkage = _require_linkage(state, reservation["linkage"])
    holder = linkage.get("holder")
    if not holder or holder.get("id") != reservation["id"]:
        raise HandOffError("reservation_not_holding", f"{reservation['id']} does not currently hold {linkage['id']}")
    # A linkage handed over at a safe stop has an open hand-off record; only
    # the reader's explicit linkage_return may close that exchange.
    open_handoff = next(
        (h for h in state["handoff_records"]
         if h["reservation"] == reservation["id"] and h["status"] == "handed"),
        None,
    )
    if open_handoff:
        raise HandOffError(
            "reader_must_return_in_person",
            "the linkage was handed over at a safe stop; use linkage_return when the reader actually gives it back",
            {"handoff": open_handoff["id"], "page_at_handoff": open_handoff["page_at_handoff"]},
        )
    _set_holder(state, linkage, None)
    reservation["status"] = "released"
    reservation["returned_seq"] = state["seq"] + 1
    resolved = _resolve_open_occupancy_todos(state, linkage["id"], "reservation released linkage", args.get("at"))
    ev = _audit(
        state,
        "reservation_released",
        {"reservation": reservation["id"], "linkage": linkage["id"], "resolved_todos": resolved},
        args.get("at"),
    )
    return {"linkage": copy.deepcopy(linkage), "resolved_todos": resolved, "seq": ev["seq"]}


def cmd_tour_commit(state: JSONDict, args: JSONDict) -> JSONDict:
    ensure_extensions(state)
    commitment_id = args["id"]
    if commitment_id in state["tour_commitments"]:
        raise HandOffError("tour_commitment_exists", f"tour commitment {commitment_id} already exists")
    linkage = _require_linkage(state, args["linkage"])
    if linkage.get("holder"):
        raise HandOffError("linkage_occupied", "cannot promise a tour stop while the linkage is held",
                           {"holder": linkage["holder"]})
    rack = _rack_for_linkage(state, linkage["id"])
    commitment = {
        "id": commitment_id,
        "linkage": linkage["id"],
        "page": int(args["page"]) if args.get("page") is not None else (rack or {}).get("page"),
        "status": "active",
        "created_seq": state["seq"] + 1,
    }
    state["tour_commitments"][commitment_id] = commitment
    _set_holder(state, linkage, {"kind": "tour", "id": commitment_id})
    ev = _audit(state, "tour_stop_committed", {"commitment": commitment_id, "linkage": linkage["id"]}, args.get("at"))
    commitment["created_seq"] = ev["seq"]
    return {"tour_commitment": copy.deepcopy(commitment), "linkage": copy.deepcopy(linkage), "seq": ev["seq"]}


def cmd_tour_complete(state: JSONDict, args: JSONDict) -> JSONDict:
    ensure_extensions(state)
    commitment = state["tour_commitments"].get(args["id"])
    if not commitment:
        raise HandOffError("unknown_tour_commitment", f"tour commitment {args['id']} is not registered")
    linkage = _require_linkage(state, commitment["linkage"])
    holder = linkage.get("holder")
    if not holder or holder.get("id") != commitment["id"]:
        raise HandOffError("tour_commitment_not_holding", "the tour stop no longer holds this linkage")
    commitment["status"] = "completed"
    _set_holder(state, linkage, None)
    resolved = _resolve_open_occupancy_todos(state, linkage["id"], "tour completed; stop promise lifted", args.get("at"))
    ev = _audit(state, "tour_stop_completed", {"commitment": commitment["id"], "resolved_todos": resolved}, args.get("at"))
    return {"linkage": copy.deepcopy(linkage), "resolved_todos": resolved, "seq": ev["seq"]}


# --------------------------------------------------------------------------- #
# Itinerary issuance and the physical advance
# --------------------------------------------------------------------------- #


def cmd_itinerary_issue(state: JSONDict, args: JSONDict) -> JSONDict:
    ensure_extensions(state)
    rack = _require_rack(state, args["rack"])
    linkage = _linkage_for_rack(state, rack)
    interface = args.get("interface", "J1")
    evidence, reasons = _knob_device_check(state, rack, interface)

    snapshot = {
        "rack": rack["id"],
        "linkage": linkage["id"],
        "page": rack["page"],
        "rack_locked": bool(rack.get("locked")),
        "bus_lever": state["bus"].get("lever"),
        "original_connected": state["bus"].get("original_connected"),
        "linkage_holder": copy.deepcopy(linkage.get("holder")),
    }
    if reasons:
        _audit(
            state,
            "itinerary_refused",
            {"rack": rack["id"], "linkage": linkage["id"], "reasons": reasons},
            args.get("at"),
        )
        return {
            "ok": False,
            "decision": "itinerary_refused",
            "reasons": reasons,
            "rack": rack["id"],
            "linkage": linkage["id"],
            "page": rack["page"],
        }

    ticket_id = _next_id(state, "itinerary", "TKT")
    ticket = {
        "id": ticket_id,
        "status": "issued",
        "rack": rack["id"],
        "linkage": linkage["id"],
        "interface": interface,
        "capability": "turn_page",
        "evidence": evidence,
        "evidence_fingerprint": list(_evidence_fingerprint(evidence, state, rack)),
        "snapshot_at_issue": snapshot,
        "order": args.get("order"),
        "fixture": args.get("fixture"),
        "requested_by": args.get("requested_by"),
        "created_seq": state["seq"] + 1,
        "consumed_seq": None,
    }
    state["itineraries"][ticket_id] = ticket
    ev = _audit(
        state,
        "itinerary_issued",
        {"ticket": ticket_id, "rack": rack["id"], "linkage": linkage["id"], "page": rack["page"]},
        args.get("at"),
    )
    ticket["created_seq"] = ev["seq"]
    return {
        "ok": True,
        "decision": "itinerary_issued",
        "ticket_id": ticket_id,
        "ticket": copy.deepcopy(ticket),
        "page": rack["page"],
        "linkage_holder_at_issue": copy.deepcopy(linkage.get("holder")),
        "seq": ev["seq"],
    }


def _record_blocked_move(
    state: JSONDict,
    kind: str,
    reasons: list[str],
    ticket: JSONDict,
    linkage: JSONDict,
    rack: JSONDict,
    args: JSONDict,
) -> JSONDict:
    todo_id = _next_id(state, "todo", "TODO")
    todo = {
        "id": todo_id,
        "kind": kind,
        "status": "open",
        "reasons": reasons,
        "ticket": ticket["id"],
        "linkage": linkage["id"],
        "rack": rack["id"],
        "page_at_request": rack["page"],
        "holder_at_request": copy.deepcopy(linkage.get("holder")),
        "requested_by": args.get("requested_by") or ticket.get("requested_by"),
        "resolution_note": None,
        "created_seq": state["seq"] + 1,
    }
    state["todos"].append(todo)
    ev = _audit(
        state,
        "rack_move_blocked",
        {"todo": todo_id, "kind": kind, "ticket": ticket["id"], "reasons": reasons},
        args.get("at"),
    )
    todo["created_seq"] = ev["seq"]
    return {
        "ok": False,
        "decision": "blocked",
        "todo_id": todo_id,
        "kind": kind,
        "reasons": reasons,
        "ticket_id": ticket["id"],
        "rack": rack["id"],
        "linkage": linkage["id"],
        "page": rack["page"],
        "holder": copy.deepcopy(linkage.get("holder")),
        "seq": ev["seq"],
    }


def cmd_rack_advance(state: JSONDict, args: JSONDict) -> JSONDict:
    ensure_extensions(state)
    ticket = state["itineraries"].get(args["ticket"])
    if not ticket:
        raise HandOffError("unknown_ticket", f"itinerary {args['ticket']} was never issued")
    if ticket["status"] != "issued":
        raise HandOffError(
            "ticket_not_issued",
            f"itinerary {ticket['id']} is {ticket['status']}; issue a new itinerary",
        )
    rack = _require_rack(state, ticket["rack"])
    linkage = _require_linkage(state, ticket["linkage"])

    # Re-validate at push time: the device-side evidence can have changed
    # after the ticket was issued.
    current_evidence, reasons = _knob_device_check(state, rack, ticket["interface"])
    stale = reasons or (
        list(_evidence_fingerprint(current_evidence, state, rack)) != ticket["evidence_fingerprint"]
    )
    if stale:
        if not reasons:
            reasons = ["device_evidence_changed_since_itinerary_was_issued"]
        return _record_blocked_move(
            state, "ticket_evidence_stale", reasons, ticket, linkage, rack, args
        )

    if rack["page"] >= rack["max_page"]:
        return _record_blocked_move(
            state,
            "rack_at_last_page",
            [f"rack already at last page {rack['max_page']}"],
            ticket,
            linkage,
            rack,
            args,
        )

    # The ticket proves the device desk was safe; it does not prove the
    # physical linkage is free.  Occupancy is adjudicated at push time.
    holder = linkage.get("holder")
    if holder is not None:
        kind = holder.get("kind")
        if kind == "reservation":
            return _record_blocked_move(
                state,
                "linkage_occupied_by_reservation",
                [f"linkage physically held by reservation {holder.get('id')} (reader {holder.get('reader')})"],
                ticket,
                linkage,
                rack,
                args,
            )
        if kind == "tour":
            return _record_blocked_move(
                state,
                "linkage_held_for_tour_stop",
                [f"tour stop commitment {holder.get('id')} has promised this page"],
                ticket,
                linkage,
                rack,
                args,
            )
        if kind == "exhibition":
            if args.get("exhibition") != holder.get("id"):
                return _record_blocked_move(
                    state,
                    "linkage_held_by_exhibition_other_owner",
                    [f"linkage reserved by exhibition {holder.get('id')}; present that exhibition id to drive it"],
                    ticket,
                    linkage,
                    rack,
                    args,
                )
        else:  # pragma: no cover - defensive, holder kinds are enumerated above
            return _record_blocked_move(
                state,
                "linkage_occupied_unknown_holder",
                [f"unknown holder kind {kind}"],
                ticket,
                linkage,
                rack,
                args,
            )

    steps = int(args.get("steps", 1))
    if steps < 1:
        raise HandOffError("bad_steps", "steps must be a positive integer")
    if rack["page"] + steps > rack["max_page"]:
        return _record_blocked_move(
            state,
            "rack_at_last_page",
            [f"requested {steps} step(s) would pass last page {rack['max_page']}"],
            ticket,
            linkage,
            rack,
            args,
        )

    from_page = rack["page"]
    rack["page"] = from_page + steps
    move = {
        "seq": state["seq"] + 1,
        "at": args.get("at") or now_iso(),
        "ticket": ticket["id"],
        "from_page": from_page,
        "to_page": rack["page"],
        "steps": steps,
        "holder": copy.deepcopy(holder),
        "requested_by": args.get("requested_by") or ticket.get("requested_by"),
    }
    rack["page_log"].append(move)
    ticket["status"] = "consumed"
    ticket["consumed_seq"] = state["seq"] + 1
    ev = _audit(
        state,
        "rack_advanced",
        {"rack": rack["id"], "ticket": ticket["id"], "from_page": from_page, "to_page": rack["page"]},
        args.get("at"),
    )
    move["seq"] = ev["seq"]
    ticket["consumed_seq"] = ev["seq"]
    return {
        "ok": True,
        "decision": "advanced",
        "ticket_id": ticket["id"],
        "rack": rack["id"],
        "linkage": linkage["id"],
        "from_page": from_page,
        "page": rack["page"],
        "to_page": rack["page"],
        "holder": copy.deepcopy(holder),
        "seq": ev["seq"],
    }


# --------------------------------------------------------------------------- #
# Exhibition blocks, urgent reads, safe-stop hand-offs to the reader
# --------------------------------------------------------------------------- #


def cmd_exhibition_block(state: JSONDict, args: JSONDict) -> JSONDict:
    ensure_extensions(state)
    exhibition_id = args["id"]
    if exhibition_id in state["exhibitions"]:
        raise HandOffError("exhibition_exists", f"exhibition {exhibition_id} already exists")
    linkage = _require_linkage(state, args["linkage"])
    if linkage.get("holder"):
        raise HandOffError(
            "linkage_occupied",
            "cannot open an exclusive exhibition block while the linkage is held",
            {"holder": linkage["holder"]},
        )
    rack = _rack_for_linkage(state, linkage["id"])
    exhibition = {
        "id": exhibition_id,
        "linkage": linkage["id"],
        "rack": rack["id"] if rack else None,
        "from_page": int(args["from_page"]) if args.get("from_page") is not None else (rack or {}).get("page"),
        "to_page": int(args["to_page"]) if args.get("to_page") is not None else None,
        "order": args.get("order"),
        "status": "active",
        "created_seq": state["seq"] + 1,
        "paused_seq": None,
        "released_seq": None,
    }
    state["exhibitions"][exhibition_id] = exhibition
    _set_holder(state, linkage, {"kind": "exhibition", "id": exhibition_id})
    ev = _audit(
        state,
        "exhibition_block_opened",
        {"exhibition": exhibition_id, "linkage": linkage["id"]},
        args.get("at"),
    )
    exhibition["created_seq"] = ev["seq"]
    return {"exhibition": copy.deepcopy(exhibition), "linkage": copy.deepcopy(linkage), "seq": ev["seq"]}


def cmd_exhibition_release(state: JSONDict, args: JSONDict) -> JSONDict:
    ensure_extensions(state)
    exhibition = state["exhibitions"].get(args["id"])
    if not exhibition:
        raise HandOffError("unknown_exhibition", f"exhibition {args['id']} is not registered")
    linkage = _require_linkage(state, exhibition["linkage"])
    holder = linkage.get("holder")
    if holder and not (holder.get("kind") == "exhibition" and holder.get("id") == exhibition["id"]):
        raise HandOffError(
            "linkage_occupied",
            "exhibition cannot release while another holder owns the linkage",
            {"holder": holder},
        )
    exhibition["status"] = "completed"
    _set_holder(state, linkage, None)
    for todo in state["todos"]:
        if todo.get("status") == "open" and todo.get("kind") == "urgent_read_waiting" \
                and todo.get("linkage") == linkage["id"]:
            todo["status"] = "resolved"
            todo["resolution_note"] = f"exhibition {exhibition['id']} ended; urgent order may now be served"
            todo["resolved_seq"] = state["seq"] + 1
    resolved = _resolve_open_occupancy_todos(state, linkage["id"], f"exhibition {exhibition['id']} released", args.get("at"))
    ev = _audit(
        state,
        "exhibition_block_released",
        {"exhibition": exhibition["id"], "resolved_todos": resolved},
        args.get("at"),
    )
    exhibition["released_seq"] = ev["seq"]
    return {"exhibition": copy.deepcopy(exhibition), "linkage": copy.deepcopy(linkage), "seq": ev["seq"]}


def cmd_urgent_read_request(state: JSONDict, args: JSONDict) -> JSONDict:
    ensure_extensions(state)
    linkage = _require_linkage(state, args["linkage"])
    holder = linkage.get("holder")
    if holder and holder.get("kind") == "exhibition":
        todo_id = _next_id(state, "todo", "TODO")
        todo = {
            "id": todo_id,
            "kind": "urgent_read_waiting",
            "status": "open",
            "order": args.get("order"),
            "linkage": linkage["id"],
            "blocking_exhibition": holder.get("id"),
            "resolution_note": None,
            "created_seq": state["seq"] + 1,
        }
        state["todos"].append(todo)
        ev = _audit(
            state,
            "urgent_read_queued_behind_exhibition",
            {"todo": todo_id, "order": args.get("order"), "exhibition": holder.get("id")},
            args.get("at"),
        )
        todo["created_seq"] = ev["seq"]
        return {
            "ok": True,
            "decision": "waiting",
            "todo_id": todo_id,
            "reason": f"exhibition {holder.get('id')} holds the linkage until its last page",
            "linkage": linkage["id"],
            "seq": ev["seq"],
        }
    ev = _audit(
        state,
        "urgent_read_accepted",
        {"order": args.get("order"), "linkage": linkage["id"]},
        args.get("at"),
    )
    return {"ok": True, "decision": "accepted", "order": args.get("order"), "linkage": linkage["id"], "seq": ev["seq"]}


def cmd_linkage_handoff(state: JSONDict, args: JSONDict) -> JSONDict:
    ensure_extensions(state)
    reservation = state["reservations"].get(args["reservation"])
    if not reservation:
        raise HandOffError("unknown_reservation", f"reservation {args['reservation']} is not registered")
    reader = reservation["reader"]
    attendance = state["attendance"].get(reader)
    if not attendance or not attendance.get("present"):
        raise HandOffError("reader_not_on_duty", f"reader {reader} must be present to take the linkage")
    linkage = _require_linkage(state, reservation["linkage"])
    rack = _rack_for_linkage(state, linkage["id"])
    actual_page = rack["page"] if rack else None
    if args.get("page") is not None and int(args["page"]) != actual_page:
        raise HandOffError(
            "handoff_page_mismatch",
            f"requested hand-off page {args['page']} differs from actual rack page {actual_page}",
            {"actual_page": actual_page},
        )

    holder = linkage.get("holder")
    paused_exhibition = None
    if holder is not None:
        if holder.get("kind") == "reservation":
            if holder.get("id") != reservation["id"]:
                raise HandOffError("linkage_occupied", "another reservation already holds this linkage",
                                   {"holder": holder})
        elif holder.get("kind") == "exhibition":
            if args.get("exhibition") != holder.get("id"):
                raise HandOffError(
                    "exhibition_owner_required",
                    f"present exhibition {holder.get('id')} to hand its linkage over at the safe stop",
                )
            paused_exhibition = state["exhibitions"][holder["id"]]
            paused_exhibition["status"] = "paused"
            paused_exhibition["paused_seq"] = state["seq"] + 1
        else:
            raise HandOffError("linkage_occupied", "cannot hand off while the linkage is held",
                               {"holder": holder})

    record = {
        "id": _next_id(state, "handoff", "HO"),
        "reservation": reservation["id"],
        "reader": reader,
        "linkage": linkage["id"],
        "rack": rack["id"] if rack else None,
        "page_at_handoff": actual_page,
        "proofread_request": args.get("request"),
        "status": "handed",
        "returned_seq": None,
        "seq": state["seq"] + 1,
    }
    state["handoff_records"].append(record)
    _set_holder(state, linkage, {"kind": "reservation", "id": reservation["id"], "reader": reader})
    reservation["status"] = "handed"
    ev = _audit(
        state,
        "linkage_handed_to_reader",
        {"reservation": reservation["id"], "page": actual_page, "request": args.get("request")},
        args.get("at"),
    )
    record["seq"] = ev["seq"]
    if paused_exhibition:
        paused_exhibition["paused_seq"] = ev["seq"]
    return {
        "handoff": copy.deepcopy(record),
        "paused_exhibition": paused_exhibition["id"] if paused_exhibition else None,
        "linkage": copy.deepcopy(linkage),
        "seq": ev["seq"],
    }


def cmd_linkage_return(state: JSONDict, args: JSONDict) -> JSONDict:
    ensure_extensions(state)
    reservation = state["reservations"].get(args["reservation"])
    if not reservation:
        raise HandOffError("unknown_reservation", f"reservation {args['reservation']} is not registered")
    linkage = _require_linkage(state, reservation["linkage"])
    holder = linkage.get("holder")
    if not holder or holder.get("kind") != "reservation" or holder.get("id") != reservation["id"]:
        raise HandOffError(
            "reservation_not_holding",
            "the reader has not actually returned the linkage; motion may not resume yet",
            {"holder": holder},
        )
    rack = _rack_for_linkage(state, linkage["id"])
    actual_page = rack["page"] if rack else None
    record = next(
        (h for h in state["handoff_records"]
         if h["reservation"] == reservation["id"] and h["status"] == "handed"),
        None,
    )
    late = bool(args.get("late"))
    if late:
        reservation["late"] = True
        slip = {
            "id": _next_id(state, "late_return", "LR"),
            "reservation": reservation["id"],
            "reader": reservation["reader"],
            "linkage": linkage["id"],
            "page_at_return": actual_page,
            "note": args.get("note", "late return slip"),
            "seq": state["seq"] + 1,
        }
        state["late_returns"].append(slip)
    _set_holder(state, linkage, None)
    reservation["status"] = "returned"
    reservation["returned_seq"] = state["seq"] + 1
    if record:
        record["status"] = "returned"
        record["page_at_return"] = actual_page
    resolved = _resolve_open_occupancy_todos(
        state, linkage["id"], f"reader {reservation['reader']} returned the linkage", args.get("at")
    )
    ev = _audit(
        state,
        "linkage_returned_by_reader",
        {"reservation": reservation["id"], "page": actual_page, "late": late, "resolved_todos": resolved},
        args.get("at"),
    )
    reservation["returned_seq"] = ev["seq"]
    return {
        "ok": True,
        "reservation": copy.deepcopy(reservation),
        "page_at_return": actual_page,
        "late": late,
        "linkage": copy.deepcopy(linkage),
        "resolved_todos": resolved,
        "seq": ev["seq"],
    }


def cmd_late_return_note(state: JSONDict, args: JSONDict) -> JSONDict:
    """A late-return slip (device receipt) that may arrive after the fact."""
    ensure_extensions(state)
    reservation = state["reservations"].get(args["reservation"])
    if not reservation:
        raise HandOffError("unknown_reservation", f"reservation {args['reservation']} is not registered")
    reservation["late"] = True
    slip = {
        "id": args.get("id") or _next_id(state, "late_return", "LR"),
        "reservation": reservation["id"],
        "reader": reservation["reader"],
        "linkage": reservation["linkage"],
        "note": args.get("note", "late return slip received"),
        "seq": state["seq"] + 1,
    }
    state["late_returns"].append(slip)
    ev = _audit(state, "late_return_slip_recorded", {"slip": slip["id"], "reservation": reservation["id"]}, args.get("at"))
    slip["seq"] = ev["seq"]
    return {"late_return": copy.deepcopy(slip), "seq": ev["seq"]}


def cmd_reservation_lookup(state: JSONDict, args: JSONDict) -> JSONDict:
    ensure_extensions(state)
    reservation = state["reservations"].get(args["reservation"])
    if not reservation:
        raise HandOffError("unknown_reservation", f"reservation {args['reservation']} is not registered")
    linkage = state["linkages"].get(reservation["linkage"])
    rack = _rack_for_linkage(state, reservation["linkage"]) if linkage else None
    todos = [t for t in state["todos"] if t.get("linkage") == reservation.get("linkage")]
    handoffs = [h for h in state["handoff_records"] if h.get("reservation") == reservation["id"]]
    return {
        "reservation": copy.deepcopy(reservation),
        "linkage": copy.deepcopy(linkage) if linkage else None,
        "actual_rack_page": rack["page"] if rack else None,
        "rack": rack["id"] if rack else None,
        "handoff_records": copy.deepcopy(handoffs),
        "todos": copy.deepcopy(todos),
        "late_returns": [lr for lr in state["late_returns"] if lr.get("reservation") == reservation["id"]],
    }


RACK_COMMANDS: dict[str, Callable[[JSONDict, JSONDict], JSONDict]] = {
    "linkage_register": cmd_linkage_register,
    "rack_register": cmd_rack_register,
    "rack_lock": cmd_rack_lock,
    "component_move_policy": cmd_component_move_policy,
    "reader_attendance": cmd_reader_attendance,
    "reader_engage": cmd_reader_engage,
    "reader_release": cmd_reader_release,
    "reservation_create": cmd_reservation_create,
    "reservation_occupy": cmd_reservation_occupy,
    "reservation_release": cmd_reservation_release,
    "reservation_lookup": cmd_reservation_lookup,
    "tour_commit": cmd_tour_commit,
    "tour_complete": cmd_tour_complete,
    "itinerary_issue": cmd_itinerary_issue,
    "rack_advance": cmd_rack_advance,
    "exhibition_block": cmd_exhibition_block,
    "exhibition_release": cmd_exhibition_release,
    "urgent_read_request": cmd_urgent_read_request,
    "linkage_handoff": cmd_linkage_handoff,
    "linkage_return": cmd_linkage_return,
    "late_return_note": cmd_late_return_note,
}
