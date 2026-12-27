#!/usr/bin/env python3
# Copyright 2026 Adam Rhys Heaton (Ap6pack) and contributors
# SPDX-License-Identifier: Apache-2.0
"""
Streamlit Scenario Editor Page - change a saved scenario and save it back.

Edits go to the server, so the game you start afterwards plays the edited
version. The fields and choices match the scenario format the API checks.
"""

import copy
import json
import os
import sys
import uuid

import requests
import streamlit as st

# Add parent directory to path for imports
sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from utils.api_client import error_detail, http

from config import API_BASE_URL, DEFAULT_TIMEOUT

st.set_page_config(page_title="Scenario Editor", page_icon="✏️", layout="wide")

SIZES = ["small", "medium", "large", "enterprise"]
POSTURES = ["immature", "developing", "defined", "managed", "optimized"]
CLASSIFICATIONS = ["public", "internal", "confidential", "restricted"]
SYSTEM_TYPES = ["server", "workstation", "network-device", "application", "database", "cloud-service"]
CRITICALITY = ["critical", "high", "medium", "low"]
SEVERITY = ["critical", "high", "medium", "low", "info"]
COMPLEXITY = ["easy", "moderate", "hard"]
SOPHISTICATION = ["nation-state", "organized-crime", "hacktivist", "script-kiddie"]


def _new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:8]}"


def _lines(text: str) -> list[str]:
    return [line.strip() for line in text.splitlines() if line.strip()]


def _start_editing(organization: dict) -> None:
    """Edit a fresh copy; a new revision gives every field a fresh key."""
    st.session_state.editing_scenario = copy.deepcopy(organization)
    st.session_state.original_scenario = copy.deepcopy(organization)
    st.session_state.editor_rev = st.session_state.get("editor_rev", 0) + 1


def _key(*parts) -> str:
    return "-".join(str(p) for p in (st.session_state.editor_rev, *parts))


def _choice(label: str, options: list[str], current, key: str) -> str:
    index = options.index(current) if current in options else 0
    return st.selectbox(label, options, index=index, key=key)


def _save(scenario: dict) -> bool:
    """Save the edited scenario on the server. Returns True when it was saved."""
    filename = scenario.get("metadata", {}).get("filename")
    if filename:
        response = http.put(f"{API_BASE_URL}/scenarios/{filename}", json=scenario, timeout=DEFAULT_TIMEOUT)
        ok = response.status_code == 200
    else:
        response = http.post(f"{API_BASE_URL}/scenarios/import", json=scenario, timeout=DEFAULT_TIMEOUT)
        ok = response.status_code == 201
    if not ok:
        st.error(f"Couldn't save: {error_detail(response)}")
        return False
    saved = response.json()
    st.session_state.generated_organization = saved
    st.session_state.active_scenario = saved
    _start_editing(saved)
    return True


st.title("✏️ Scenario Editor")
st.markdown("Change a scenario, including one you imported, then save it before you play")
st.markdown("---")

organization = st.session_state.get("generated_organization")

if not organization:
    st.info("💡 No scenario loaded. Load a saved scenario or create one in the Scenario Builder.")
    st.markdown("### 📚 Saved Scenarios")
    try:
        response = http.get(f"{API_BASE_URL}/scenarios/list", timeout=DEFAULT_TIMEOUT)
        if response.status_code == 200:
            scenarios = response.json()
            if not scenarios:
                st.info("No saved scenarios found.")
            for item in scenarios:
                col1, col2, col3 = st.columns([3, 1, 1])
                with col1:
                    st.markdown(f"**{item['name']}**")
                    st.caption(f"{item['industry']} • {item['size']} • Created: {item['created_at'][:10]}")
                with col2:
                    if st.button("✏️ Edit", key=f"edit_{item['filename']}", use_container_width=True):
                        loaded = http.get(f"{API_BASE_URL}/scenarios/{item['filename']}", timeout=DEFAULT_TIMEOUT)
                        if loaded.status_code == 200:
                            st.session_state.generated_organization = loaded.json()
                            st.rerun()
                        else:
                            st.error(f"Failed to load scenario: {error_detail(loaded)}")
                with col3:
                    if st.button("🗑️ Delete", key=f"delete_{item['filename']}", use_container_width=True):
                        deleted = http.delete(f"{API_BASE_URL}/scenarios/{item['filename']}", timeout=DEFAULT_TIMEOUT)
                        if deleted.status_code == 200:
                            st.success(f"✅ Deleted {item['name']}")
                            st.rerun()
                        else:
                            st.error(f"Failed to delete scenario: {error_detail(deleted)}")
                st.markdown("---")
        else:
            st.warning(f"Failed to load scenarios (HTTP {response.status_code})")
    except requests.exceptions.RequestException:
        st.error("Network error: Could not connect to API server")

    if st.button("📋 Go to Scenario Builder", type="primary"):
        st.switch_page("pages/1_Scenario_Builder.py")
    st.stop()

# A different scenario was loaded since the last edit: start over with it.
editing = st.session_state.get("editing_scenario")
if editing is None or editing.get("metadata", {}).get("filename") != organization.get("metadata", {}).get("filename"):
    _start_editing(organization)

scenario = st.session_state.editing_scenario
st.info(f"📝 Editing: **{scenario.get('name', 'Unnamed Organization')}**")

tab_org, tab_systems, tab_actors, tab_json = st.tabs(
    ["🏢 Organization", "💻 Departments & Systems", "👤 Threat Actors", "🧾 JSON"]
)

with tab_org:
    col1, col2 = st.columns(2)
    with col1:
        scenario["name"] = st.text_input("Organization name", value=scenario.get("name", ""), key=_key("org", "name"))
        scenario["industry"] = st.text_input(
            "Industry", value=scenario.get("industry", ""), key=_key("org", "industry")
        )
        scenario["size"] = _choice("Size", SIZES, scenario.get("size"), _key("org", "size"))
        scenario["security_posture"] = _choice(
            "Security posture", POSTURES, scenario.get("security_posture"), _key("org", "posture")
        )
    with col2:
        scenario["description"] = st.text_area(
            "Description", value=scenario.get("description", ""), height=150, key=_key("org", "desc")
        )
        scenario["compliance_frameworks"] = _lines(
            st.text_area(
                "Compliance frameworks (one per line)",
                value="\n".join(scenario.get("compliance_frameworks", [])),
                key=_key("org", "frameworks"),
            )
        )

with tab_systems:
    departments = scenario.setdefault("departments", [])
    for dept in list(departments):
        dept.setdefault("id", _new_id("dept"))
        did = dept["id"]
        with st.expander(f"🏬 {dept.get('name') or 'New department'}", expanded=False):
            dept["name"] = st.text_input("Department name", value=dept.get("name", ""), key=_key(did, "name"))
            dept["business_function"] = st.text_input(
                "What it does", value=dept.get("business_function", ""), key=_key(did, "function")
            )
            dept["data_classification"] = _choice(
                "Data classification", CLASSIFICATIONS, dept.get("data_classification"), _key(did, "class")
            )
            dept["description"] = st.text_area(
                "Description", value=dept.get("description", ""), key=_key(did, "desc"), height=68
            )

            systems = dept.setdefault("systems", [])
            for system in list(systems):
                system.setdefault("id", _new_id("sys"))
                sid = system["id"]
                st.markdown(f"#### 💻 {system.get('name') or 'New system'}")
                c1, c2, c3 = st.columns(3)
                with c1:
                    system["name"] = st.text_input("System name", value=system.get("name", ""), key=_key(sid, "name"))
                    system["os"] = (
                        st.text_input("Operating system", value=system.get("os") or "", key=_key(sid, "os")) or None
                    )
                with c2:
                    system["type"] = _choice("Type", SYSTEM_TYPES, system.get("type"), _key(sid, "type"))
                    system["criticality"] = _choice(
                        "Criticality", CRITICALITY, system.get("criticality"), _key(sid, "crit")
                    )
                with c3:
                    system["security_controls"] = _lines(
                        st.text_area(
                            "Security controls (one per line)",
                            value="\n".join(system.get("security_controls", [])),
                            key=_key(sid, "controls"),
                            height=100,
                        )
                    )
                system["description"] = st.text_input(
                    "Description", value=system.get("description", ""), key=_key(sid, "desc")
                )

                vulns = system.setdefault("vulnerabilities", [])
                for vuln in list(vulns):
                    vuln.setdefault("id", _new_id("vuln"))
                    vid = vuln["id"]
                    v1, v2, v3, v4 = st.columns([3, 1, 1, 1])
                    with v1:
                        vuln["name"] = st.text_input("Weakness", value=vuln.get("name", ""), key=_key(vid, "name"))
                    with v2:
                        vuln["severity"] = _choice("Severity", SEVERITY, vuln.get("severity"), _key(vid, "sev"))
                    with v3:
                        vuln["exploitation_complexity"] = _choice(
                            "Effort to exploit", COMPLEXITY, vuln.get("exploitation_complexity"), _key(vid, "cx")
                        )
                    with v4:
                        vuln["cve_id"] = (
                            st.text_input("CVE (optional)", value=vuln.get("cve_id") or "", key=_key(vid, "cve"))
                            or None
                        )
                    w1, w2 = st.columns([5, 1])
                    with w1:
                        vuln["remediation"] = st.text_input(
                            "Fix", value=vuln.get("remediation", ""), key=_key(vid, "fix")
                        )
                    with w2:
                        if st.button("Remove weakness", key=_key(vid, "del")):
                            vulns.remove(vuln)
                            st.rerun()
                    vuln.setdefault("description", "")
                    vuln.setdefault("affected_systems", [sid])

                b1, b2 = st.columns(2)
                with b1:
                    if st.button("➕ Add weakness", key=_key(sid, "add-vuln")):
                        vulns.append(
                            {
                                "id": _new_id("vuln"),
                                "name": "",
                                "description": "",
                                "severity": "medium",
                                "exploitation_complexity": "moderate",
                                "remediation": "",
                                "affected_systems": [sid],
                            }
                        )
                        st.rerun()
                with b2:
                    if st.button("🗑️ Remove system", key=_key(sid, "del")):
                        systems.remove(system)
                        st.rerun()
                st.markdown("---")

            d1, d2 = st.columns(2)
            with d1:
                if st.button("➕ Add system", key=_key(did, "add-sys")):
                    systems.append(
                        {
                            "id": _new_id("sys"),
                            "name": "",
                            "description": "",
                            "type": "server",
                            "criticality": "medium",
                            "vulnerabilities": [],
                        }
                    )
                    st.rerun()
            with d2:
                if st.button("🗑️ Remove department", key=_key(did, "del")):
                    departments.remove(dept)
                    st.rerun()

    if st.button("➕ Add department", key=_key("add-dept")):
        departments.append(
            {
                "id": _new_id("dept"),
                "name": "",
                "description": "",
                "business_function": "",
                "data_classification": "internal",
                "systems": [],
            }
        )
        st.rerun()

with tab_actors:
    actors = scenario.setdefault("threat_actors", [])
    for actor in list(actors):
        actor.setdefault("id", _new_id("ta"))
        aid = actor["id"]
        with st.expander(f"👤 {actor.get('name') or 'New threat actor'}", expanded=False):
            actor["name"] = st.text_input("Name", value=actor.get("name", ""), key=_key(aid, "name"))
            actor["description"] = st.text_area(
                "Description", value=actor.get("description", ""), key=_key(aid, "desc"), height=68
            )
            c1, c2 = st.columns(2)
            with c1:
                actor["motivation"] = st.text_input(
                    "Motivation", value=actor.get("motivation", ""), key=_key(aid, "motive")
                )
                actor["sophistication"] = _choice(
                    "Sophistication", SOPHISTICATION, actor.get("sophistication"), _key(aid, "soph")
                )
            with c2:
                actor["attack_techniques"] = _lines(
                    st.text_area(
                        "MITRE ATT&CK technique IDs (one per line)",
                        value="\n".join(actor.get("attack_techniques", [])),
                        key=_key(aid, "techniques"),
                        height=100,
                    )
                )
            actor["ttps"] = _lines(
                st.text_area(
                    "How they operate (one per line)",
                    value="\n".join(actor.get("ttps", [])),
                    key=_key(aid, "ttps"),
                    height=100,
                )
            )
            if st.button("🗑️ Remove threat actor", key=_key(aid, "del")):
                actors.remove(actor)
                st.rerun()

    if st.button("➕ Add threat actor", key=_key("add-actor")):
        actors.append(
            {
                "id": _new_id("ta"),
                "name": "",
                "description": "",
                "motivation": "",
                "sophistication": "organized-crime",
                "ttps": [],
                "attack_techniques": [],
            }
        )
        st.rerun()

with tab_json:
    st.caption("Edit the whole scenario as JSON, for anything the other tabs don't cover.")
    raw = st.text_area("Scenario JSON", value=json.dumps(scenario, indent=2), height=400, key=_key("json"))
    if st.button("Apply JSON", key=_key("apply-json")):
        try:
            parsed = json.loads(raw)
        except ValueError as e:
            st.error(f"That isn't valid JSON: {e}")
            parsed = None
        if parsed is not None and not isinstance(parsed, dict):
            st.error("The scenario must be a JSON object.")
        elif parsed is not None:
            parsed.setdefault("metadata", {})["filename"] = scenario.get("metadata", {}).get("filename")
            st.session_state.editing_scenario = parsed
            st.session_state.editor_rev += 1
            st.rerun()

st.markdown("---")
col1, col2, col3, col4 = st.columns(4)
with col1:
    if st.button("↩️ Undo unsaved changes", use_container_width=True):
        _start_editing(st.session_state.original_scenario)
        st.rerun()
with col2:
    if st.button("💾 Save changes", use_container_width=True, type="primary") and _save(scenario):
        st.success("✅ Saved. Games you start now use this version.")
with col3:
    if st.button("🎮 Save & Start War Game", use_container_width=True, type="primary") and _save(scenario):
        st.switch_page("pages/2_War_Game.py")
with col4:
    st.download_button(
        "⬇️ Download as JSON",
        data=json.dumps(scenario, indent=2),
        file_name=f"{(scenario.get('name') or 'scenario').replace(' ', '_')}.json",
        mime="application/json",
        use_container_width=True,
    )

with st.sidebar:
    st.markdown("## Navigation")
    if st.button("🏠 Home", use_container_width=True):
        st.switch_page("Home.py")
    if st.button("📋 Scenario Builder", use_container_width=True):
        st.switch_page("pages/1_Scenario_Builder.py")
    st.markdown("---")
    st.markdown("## Tips")
    st.markdown("""
    - Changes stay on this page until you **Save**.
    - Weaknesses are what the attacker can use to get in or move on.
    - Leave out anything confidential, or use sanitized names.
    """)
