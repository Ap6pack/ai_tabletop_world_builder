#!/usr/bin/env python3
# Copyright 2026 Adam Rhys Heaton (Ap6pack) and contributors
# SPDX-License-Identifier: Apache-2.0
"""
Streamlit Scenario Builder Page - Generate cybersecurity training scenarios.
"""

import os
import sys

import requests
import streamlit as st

# Add parent directory to path for imports
sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from constants import COMPLEXITY_LEVELS, DIFFICULTY_LEVELS, ORG_SIZES, PLAYER_ROLES, SCENARIO_TYPES
from utils.api_client import error_detail, http

from config import API_BASE_URL, DEFAULT_TIMEOUT

st.set_page_config(page_title="Scenario Builder", page_icon="", layout="wide")

st.title("Scenario Builder")
st.markdown("Generate custom cybersecurity training scenarios")
st.markdown("---")

# Initialize session state
if "generated_organization" not in st.session_state:
    st.session_state.generated_organization = None

SEVERITY_ORDER = {"critical": 0, "high": 1, "medium": 2, "low": 3}


def _use_imported(organization: dict) -> None:
    """Make an imported environment the scenario every other page works from."""
    st.session_state.generated_organization = organization
    st.session_state.active_scenario = organization
    st.session_state.scenario_metadata = {
        "scenario_type": "incident-response",
        "difficulty": "intermediate",
        "duration_minutes": organization.get("metadata", {}).get("duration_minutes", 60),
        "focus_areas": [],
        "player_role": "soc-analyst",
    }


def _import_environment(body: bytes) -> None:
    response = http.post(
        f"{API_BASE_URL}/scenarios/import",
        data=body,
        headers={"Content-Type": "application/json"},
        timeout=DEFAULT_TIMEOUT,
    )
    if response.status_code == 201:
        organization = response.json()
        _use_imported(organization)
        st.success(f"Imported {organization['name']}. Review it below or open the Scenario Editor.")
    else:
        st.error(f"Couldn't import it: {error_detail(response)}")


with st.expander("Use your own environment instead"):
    st.markdown(
        "Describe your own systems in a JSON file and play against them. No AI writes or reads the file "
        "when you import it. Leave out anything confidential, or use sanitized names. To keep play on "
        "your machine too, choose Ollama in Settings."
    )
    try:
        example = http.get(f"{API_BASE_URL}/scenarios/example-environment", timeout=DEFAULT_TIMEOUT)
        if example.status_code == 200:
            st.download_button(
                "Download the example file",
                data=example.content,
                file_name="my-environment.json",
                mime="application/json",
            )
    except requests.exceptions.RequestException:
        example = None
    uploaded = st.file_uploader("Your environment file", type=["json"])
    col_a, col_b = st.columns(2)
    with col_a:
        if st.button("Import my file", disabled=uploaded is None, use_container_width=True):
            _import_environment(uploaded.getvalue())
    with col_b:
        if st.button("Import the example", disabled=example is None, use_container_width=True):
            _import_environment(example.content)

# Scenario configuration
st.markdown("### Scenario Configuration")

col1, col2 = st.columns(2)

with col1:
    industry = st.selectbox(
        "Industry Sector",
        [
            "Financial Services",
            "Healthcare",
            "Technology",
            "Retail",
            "Manufacturing",
            "Government",
            "Education",
            "Energy/Utilities",
        ],
    )

    organization_size = st.selectbox(
        "Organization Size", ["Small (< 100 employees)", "Medium (100-1000)", "Large (1000-5000)", "Enterprise (5000+)"]
    )

    complexity = st.select_slider("Scenario Complexity", options=["Basic", "Moderate", "Complex"], value="Moderate")

with col2:
    scenario_type = st.selectbox(
        "Scenario Type", ["Incident Response", "Threat Hunting", "Vulnerability Management", "Compliance Audit"]
    )

    difficulty = st.selectbox("Difficulty Level", ["Beginner", "Intermediate", "Advanced", "Expert"])

    duration = st.slider("Expected Duration (minutes)", min_value=15, max_value=240, value=60, step=15)

# Focus areas
st.markdown("### Focus Areas")
focus_areas = st.multiselect(
    "Select specific threat types or security domains to emphasize:",
    [
        "Ransomware",
        "Phishing/Social Engineering",
        "Insider Threats",
        "APT/Nation-State",
        "Data Exfiltration",
        "Malware Analysis",
        "Network Intrusion",
        "Cloud Security",
        "Zero-Day Vulnerabilities",
        "Supply Chain Attacks",
    ],
)

# Player role
st.markdown("### Player Role")
player_role = st.radio("What role will trainees assume?", list(PLAYER_ROLES.keys()))

# Learning objectives
st.markdown("### Learning Objectives")
learning_objectives = st.text_area(
    "Specific skills or knowledge to develop (optional):",
    placeholder="e.g., Practice log analysis, improve threat detection, understand attack chains",
    height=100,
)

st.markdown("---")

# Generate button
col1, col2, col3 = st.columns([2, 1, 2])
with col2:
    if st.button("Generate Scenario", use_container_width=True, type="primary"):
        # Create a progress container
        progress_text = st.empty()
        progress_bar = st.progress(0)

        try:
            progress_text.text("🔧 Preparing scenario generation...")
            progress_bar.progress(10)

            # Prepare API request using constants for proper mapping
            payload = {
                "industry": industry,
                "size": ORG_SIZES.get(organization_size, "medium"),
                "complexity": COMPLEXITY_LEVELS.get(complexity, "moderate"),
                "focus_areas": focus_areas if focus_areas else None,
                "num_departments": 3,
                "duration_minutes": duration,
            }

            progress_text.text("🏢 Generating organization profile...")
            progress_bar.progress(20)

            # Call API with extended timeout
            response = http.post(
                f"{API_BASE_URL}/scenarios/generate",
                json=payload,
                timeout=180,  # Increased to 3 minutes
            )

            progress_bar.progress(90)

            if response.status_code == 200:
                organization_data = response.json()
                progress_bar.progress(100)
                progress_text.empty()
                progress_bar.empty()

                st.success("✅ Scenario generated successfully!")

                # Store full organization data in both session state keys for compatibility
                st.session_state.generated_organization = organization_data
                st.session_state.active_scenario = organization_data  # For War Game page
                st.session_state.scenario_metadata = {
                    "scenario_type": SCENARIO_TYPES.get(scenario_type, "incident-response"),
                    "difficulty": DIFFICULTY_LEVELS.get(difficulty, "intermediate"),
                    "duration_minutes": duration,
                    "focus_areas": focus_areas,
                    "player_role": PLAYER_ROLES.get(player_role, "soc-analyst"),
                }
            else:
                progress_text.empty()
                progress_bar.empty()
                st.error(f"❌ Failed to generate scenario: {response.status_code}")
                st.error(error_detail(response))

        except requests.exceptions.Timeout:
            progress_text.empty()
            progress_bar.empty()
            st.error("⏱️ Request timed out after 3 minutes.")
            st.warning("**Troubleshooting tips:**")
            st.markdown("""
            - The LLM API might be slow or rate-limited
            - Try reducing complexity to 'Basic'
            - Check your API key and quotas
            - Review backend logs for errors
            """)
        except requests.exceptions.ConnectionError:
            progress_text.empty()
            progress_bar.empty()
            st.error(f"🔌 Could not connect to API. Make sure the backend is running on {API_BASE_URL}")
            st.info("Run: `uvicorn api.main:app --reload`")
        except Exception as e:
            progress_text.empty()
            progress_bar.empty()
            st.error(f"❌ Error: {str(e)}")
            st.info("Check the backend logs for more details.")

# Display generated scenario
if st.session_state.generated_organization:
    st.markdown("---")
    st.markdown("### Generated Scenario")

    org = st.session_state.generated_organization
    systems = [s for dept in org.get("departments", []) for s in dept.get("systems", [])]
    vulnerabilities = [v for s in systems for v in s.get("vulnerabilities", [])]
    metadata = st.session_state.get("scenario_metadata", {})

    col1, col2, col3 = st.columns(3)
    with col1:
        st.metric("Organization", org.get("name", "Unknown"))
        st.metric("Industry", org.get("industry", "Unknown"))
    with col2:
        st.metric("Size", org.get("size", "Unknown").capitalize())
        st.metric("Security Posture", org.get("security_posture", "Unknown").capitalize())
    with col3:
        st.metric("Departments", len(org.get("departments", [])))
        st.metric("Systems", len(systems))

    # Organization details
    with st.expander("Organization Details", expanded=True):
        st.markdown("**Organization Profile:**")
        st.markdown(f"- **Name:** {org.get('name', 'N/A')}")
        st.markdown(f"- **Industry:** {org.get('industry', 'N/A')}")
        st.markdown(f"- **Size:** {org.get('size', 'N/A').capitalize()}")
        st.markdown(f"- **Security Posture:** {org.get('security_posture', 'N/A').capitalize()}")
        st.markdown(f"- **Description:** {org.get('description', 'N/A')}")

        st.markdown("\n**Infrastructure:**")
        st.markdown(f"- **Departments:** {len(org.get('departments', []))}")
        st.markdown(f"- **Systems:** {len(systems)}")
        st.markdown(f"- **Vulnerabilities:** {len(vulnerabilities)}")
        st.markdown(f"- **Threat Actors:** {len(org.get('threat_actors', []))}")

        if org.get("compliance_frameworks"):
            st.markdown(f"\n**Compliance Frameworks:** {', '.join(org['compliance_frameworks'])}")

    # Departments
    if org.get("departments"):
        with st.expander("Departments & Systems"):
            for dept in org["departments"]:
                st.markdown(f"### {dept.get('name', 'Unknown Department')}")
                st.markdown(f"*{dept.get('description', '')}")
                st.markdown(f"**Business Function:** {dept.get('business_function', 'N/A')}")
                st.markdown(f"**Data Classification:** {dept.get('data_classification', 'N/A').capitalize()}")

                # Show systems in this department
                dept_systems = [
                    s for s in org.get("systems", []) if any(s["id"] in sys_id for sys_id in dept.get("systems", []))
                ]
                if dept_systems:
                    st.markdown(f"**Systems ({len(dept_systems)}):**")
                    for sys in dept_systems[:3]:  # Show first 3
                        st.markdown(f"  - {sys.get('name', 'Unknown')} ({sys.get('type', 'unknown')})")
                st.markdown("---")

    # Vulnerabilities
    if vulnerabilities:
        with st.expander("Vulnerabilities Discovered"):
            vuln_count = {"critical": 0, "high": 0, "medium": 0, "low": 0}
            for vuln in vulnerabilities:
                severity = vuln.get("severity", "low")
                vuln_count[severity] = vuln_count.get(severity, 0) + 1

            col1, col2, col3, col4 = st.columns(4)
            col1.metric("🔴 Critical", vuln_count["critical"])
            col2.metric("🟠 High", vuln_count["high"])
            col3.metric("🟡 Medium", vuln_count["medium"])
            col4.metric("🟢 Low", vuln_count["low"])

            st.markdown("\n**Top Vulnerabilities:**")
            for vuln in sorted(vulnerabilities, key=lambda v: SEVERITY_ORDER.get(v.get("severity"), 9))[
                :5
            ]:  # Show top 5
                severity_emoji = {"critical": "🔴", "high": "🟠", "medium": "🟡", "low": "🟢"}
                st.markdown(f"{severity_emoji.get(vuln.get('severity'), '⚪')} **{vuln.get('name', 'Unknown')}**")
                st.markdown(f"  - Severity: {vuln.get('severity', 'unknown').upper()}")
                if vuln.get("cve_id"):
                    st.markdown(f"  - CVE: {vuln['cve_id']}")
                st.markdown(f"  - {vuln.get('description', '')[:200]}...")
                st.markdown("")

    # Threat actors
    if org.get("threat_actors"):
        with st.expander("Threat Landscape"):
            for actor in org["threat_actors"]:
                st.markdown(f"### {actor.get('name', 'Unknown Threat Actor')}")
                st.markdown(f"*{actor.get('description', '')}")
                st.markdown(f"**Motivation:** {actor.get('motivation', 'unknown').capitalize()}")
                st.markdown(f"**Sophistication:** {actor.get('sophistication', 'unknown').replace('-', ' ').title()}")

                if actor.get("ttps"):
                    st.markdown("**TTPs:**")
                    for ttp in actor["ttps"][:5]:
                        st.markdown(f"  - {ttp}")

                if actor.get("targets"):
                    st.markdown(f"**Targets:** {', '.join(actor['targets'])}")
                st.markdown("---")

    # Action buttons
    st.markdown("---")
    col1, col2, col3, col4 = st.columns(4)

    with col1:
        # Scenario is automatically saved by the API
        st.info("✅ Auto-saved")

    with col2:
        if st.button("✏️ Customize Scenario", use_container_width=True):
            st.session_state.active_scenario = org
            st.session_state.scenario_metadata = metadata
            st.switch_page("pages/5_Scenario_Editor.py")

    with col3:
        if st.button("🎮 Start War Game", use_container_width=True, type="primary"):
            st.session_state.active_scenario = org
            st.session_state.scenario_metadata = metadata
            st.switch_page("pages/2_War_Game.py")

    with col4:
        if st.button("🔄 Generate New", use_container_width=True):
            st.session_state.generated_organization = None
            st.session_state.scenario_metadata = None
            st.rerun()

# Sidebar
with st.sidebar:
    st.markdown("## Saved Scenarios")

    try:
        # List scenarios from API
        response = http.get(f"{API_BASE_URL}/scenarios/list", timeout=DEFAULT_TIMEOUT)
        if response.status_code == 200:
            scenarios_list = response.json()

            if scenarios_list:
                st.metric("Total Scenarios", len(scenarios_list))

                st.markdown("**Recent scenarios:**")
                for scenario in scenarios_list[:5]:  # Show first 5
                    st.markdown(f"- {scenario['name']} ({scenario['industry']})")

                if len(scenarios_list) > 5:
                    st.caption(f"+ {len(scenarios_list) - 5} more...")

                st.info("💡 Load scenarios from the War Game page sidebar")
            else:
                st.info("No saved scenarios yet. Generate one to get started!")
        else:
            st.warning("Could not load scenarios list")
    except requests.exceptions.ConnectionError:
        st.warning("API not connected")
    except Exception as e:
        st.warning(f"Error loading scenarios: {str(e)}")

    st.markdown("---")
    st.markdown("## Help")
    with st.expander("How to use"):
        st.markdown("""
        1. **Configure** your scenario parameters
        2. **Generate** a custom organization and threat landscape
        3. **Review** the generated scenario details
        4. **Customize** the scenario (optional)
        5. **Start War Game** to begin training
        """)
