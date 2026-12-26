#!/usr/bin/env python3
# Copyright 2026 Adam Rhys Heaton (Ap6pack) and contributors
# SPDX-License-Identifier: Apache-2.0
"""
PDF and CSV Report Generator for After Action Review exports.

Generates formatted PDF reports from AAR data using fpdf2, and CSV exports
from game session timelines for downstream analysis.
"""

import csv
import io
from datetime import datetime
from typing import Any

from fpdf import FPDF
from fpdf.fonts import FontFace

from api.extensions import Branding
from api.utils.logger import setup_logger

logger = setup_logger(__name__)

_DEFAULT_ACCENT = (30, 30, 80)
_DEFAULT_SECTION = (40, 40, 100)


class _ReportPDF(FPDF):
    """FPDF with an accent colour and an optional footer line on every page."""

    accent: tuple[int, int, int] = _DEFAULT_ACCENT
    section_color: tuple[int, int, int] = _DEFAULT_SECTION
    footer_text: str = ""

    def footer(self) -> None:  # called by fpdf2 at the end of each page
        if not self.footer_text:
            return
        self.set_y(-12)
        self.set_font("Helvetica", size=8)
        self.set_text_color(110, 110, 110)
        self.cell(0, 6, self.footer_text, align="C")
        self.set_text_color(0, 0, 0)


def _latin1(text: str) -> str:
    """Core PDF fonts only cover Latin-1; replace anything else rather than fail."""
    return text.encode("latin-1", "replace").decode("latin-1")


class ReportGenerator:
    """Generates PDF and CSV reports from AAR and game session data."""

    PAGE_WIDTH = 190  # usable width in mm (A4 with 10mm margins)

    def __init__(self) -> None:
        """Initialize the report generator."""
        self.font_family = "Helvetica"

    def generate_pdf(
        self,
        aar_report: dict[str, Any],
        game_state: dict[str, Any] | None = None,
        branding: Branding | None = None,
    ) -> bytes:
        """Generate a PDF report from AAR data.

        Args:
            aar_report: Serialized AARReport dict.
            game_state: Optional serialized GameState dict for extra context.
            branding: Optional logo, colour, name and footer of the organization that ran the exercise.

        Returns:
            PDF file contents as bytes.
        """
        logger.info(f"Generating PDF report for session {aar_report.get('session_id', 'unknown')}")

        pdf = _ReportPDF()
        if branding is not None:
            if branding.primary_color:
                pdf.accent = branding.primary_color
                pdf.section_color = branding.primary_color
            pdf.footer_text = _latin1(branding.footer_text or "")
        pdf.set_auto_page_break(auto=True, margin=15)
        pdf.add_page()

        # --- Header ---
        if branding is not None and branding.logo_png:
            try:
                pdf.image(io.BytesIO(branding.logo_png), x=10, y=8, h=14)
                pdf.set_y(24)
            except Exception as exc:  # a broken logo must not cost the customer their report
                logger.warning("Could not draw report logo: %s", exc)
        self._add_header(pdf, "After Action Review Report")
        pdf.set_font(self.font_family, size=10)
        if branding is not None and branding.organization_name:
            pdf.cell(0, 6, _latin1(f"Prepared by: {branding.organization_name}"), new_x="LMARGIN", new_y="NEXT")
        pdf.cell(0, 6, f"Session ID: {aar_report.get('session_id', 'N/A')}", new_x="LMARGIN", new_y="NEXT")
        generated_at = aar_report.get("generated_at", "")
        if isinstance(generated_at, datetime):
            generated_at = generated_at.strftime("%Y-%m-%d %H:%M:%S UTC")
        pdf.cell(0, 6, f"Generated: {generated_at}", new_x="LMARGIN", new_y="NEXT")
        pdf.ln(4)

        # --- Summary Section ---
        self._add_section(pdf, "Summary")
        grade = aar_report.get("overall_grade", "N/A")
        r, g, b = self._grade_color(grade)
        pdf.set_font(self.font_family, "B", 28 if len(grade) == 1 else 12)
        pdf.set_text_color(r, g, b)
        pdf.cell(30, 16, grade, new_x="END", new_y="LAST")
        pdf.set_text_color(0, 0, 0)
        pdf.set_font(self.font_family, size=10)
        pdf.multi_cell(0, 6, aar_report.get("summary", ""), new_x="LMARGIN", new_y="NEXT")
        pdf.ln(4)

        if aar_report.get("ai_feedback"):
            self._add_section(pdf, "Coaching Note")
            pdf.set_font(self.font_family, size=10)
            pdf.multi_cell(0, 6, aar_report["ai_feedback"], new_x="LMARGIN", new_y="NEXT")
            pdf.ln(4)

        # --- Score Breakdown ---
        breakdown = aar_report.get("score_breakdown", {})
        if breakdown:
            self._add_section(pdf, "Score Breakdown")
            headers = ["Category", "Points"]
            rows = [[k.replace("_", " ").title(), str(v)] for k, v in breakdown.items()]
            self._add_table(pdf, headers, rows)
            pdf.ln(4)

        # --- Timeline Analysis ---
        timeline = aar_report.get("timeline_analysis", [])
        if timeline:
            self._add_section(pdf, "Timeline Analysis")
            for number, decision in enumerate(timeline, 1):
                self._add_decision(pdf, number, decision)
            pdf.ln(2)

        # --- Strengths & Weaknesses ---
        for title, mark in (("Strengths", "+"), ("Weaknesses", "-")):
            items = aar_report.get(title.lower(), [])
            if items:
                self._add_section(pdf, title)
                pdf.set_font(self.font_family, size=10)
                for item in items:
                    pdf.multi_cell(0, 6, f"{mark} {item}", new_x="LMARGIN", new_y="NEXT")
                pdf.ln(4)

        # --- Recommendations ---
        recommendations = aar_report.get("recommendations", [])
        if recommendations:
            self._add_section(pdf, "Recommendations")
            pdf.set_font(self.font_family, size=10)
            for idx, rec in enumerate(recommendations, 1):
                pdf.multi_cell(0, 6, f"{idx}. {rec}", new_x="LMARGIN", new_y="NEXT")
            pdf.ln(4)

        # --- Metrics ---
        metrics = aar_report.get("metrics", {})
        if metrics:
            self._add_section(pdf, "Performance Metrics")
            headers = ["Metric", "Value", "Target"]
            rows = []
            for name, data in metrics.items():
                if isinstance(data, dict):
                    rows.append(
                        [
                            name.replace("_", " ").title(),
                            str(data.get("value", "")),
                            "N/A" if data.get("benchmark") is None else str(data["benchmark"]),
                        ]
                    )
            self._add_table(pdf, headers, rows)

        pdf_bytes = pdf.output()
        logger.info(f"PDF generated: {len(pdf_bytes)} bytes for session {aar_report.get('session_id', 'unknown')}")
        return bytes(pdf_bytes)

    def generate_csv(self, game_state: dict[str, Any]) -> str:
        """Generate a CSV string from the game state incident timeline.

        Args:
            game_state: Serialized GameState dict.

        Returns:
            CSV-formatted string with timeline events.
        """
        logger.info(f"Generating CSV for session {game_state.get('session_id', 'unknown')}")
        output = io.StringIO()
        fieldnames = ["timestamp", "event_type", "description", "severity", "actor"]
        writer = csv.DictWriter(output, fieldnames=fieldnames)
        writer.writeheader()

        for event in game_state.get("incident_timeline", []):
            timestamp = event.get("timestamp", "")
            if isinstance(timestamp, datetime):
                timestamp = timestamp.isoformat()
            writer.writerow(
                {
                    "timestamp": timestamp,
                    "event_type": event.get("event_type", ""),
                    "description": event.get("description", ""),
                    "severity": event.get("severity", ""),
                    "actor": event.get("actor", ""),
                }
            )

        csv_str = output.getvalue()
        output.close()
        return csv_str

    # ------------------------------------------------------------------
    # Private helpers
    # ------------------------------------------------------------------

    def _add_header(self, pdf: FPDF, title: str) -> None:
        """Add a page header with the given title."""
        accent = getattr(pdf, "accent", _DEFAULT_ACCENT)
        pdf.set_font(self.font_family, "B", 18)
        pdf.set_text_color(*accent)
        pdf.cell(0, 12, title, new_x="LMARGIN", new_y="NEXT", align="C")
        pdf.set_draw_color(*accent)
        pdf.line(10, pdf.get_y(), 200, pdf.get_y())
        pdf.ln(4)
        pdf.set_text_color(0, 0, 0)

    def _add_section(self, pdf: FPDF, title: str) -> None:
        """Add a section heading."""
        pdf.set_font(self.font_family, "B", 13)
        pdf.set_text_color(*getattr(pdf, "section_color", _DEFAULT_SECTION))
        pdf.cell(0, 9, title, new_x="LMARGIN", new_y="NEXT")
        pdf.set_text_color(0, 0, 0)

    def _add_table(self, pdf: FPDF, headers: list[str], rows: list[list[str]]) -> None:
        """Add a simple table with headers and rows."""
        pdf.set_font(self.font_family, size=9)
        heading = FontFace(emphasis="BOLD", fill_color=(220, 220, 240))
        with pdf.table(width=self.PAGE_WIDTH, align="LEFT", headings_style=heading, text_align="LEFT") as table:
            table.row(headers)
            for row in rows:
                table.row(row)

    def _add_decision(self, pdf: FPDF, number: int, decision: dict[str, Any]) -> None:
        """Add one decision in full: what was done, how it was judged and why."""

        def line(text: str, style: str = "", size: int = 9) -> None:
            pdf.set_font(self.font_family, style, size)
            pdf.multi_cell(0, 5, text, new_x="LMARGIN", new_y="NEXT")

        line(f"{number}. {decision.get('action', '')}", "B", 10)
        line(f"{str(decision.get('category', '')).title()}, judged {decision.get('quality_score', 'N/A')}/100")
        if decision.get("reasoning"):
            line(decision["reasoning"])
        if decision.get("better_alternative"):
            line(f"Better option: {decision['better_alternative']}")
        pdf.ln(2)

    @staticmethod
    def _grade_color(grade: str) -> tuple[int, int, int]:
        """Return an RGB tuple for the given letter grade.

        A = green, B = blue, C = yellow, D = orange, F = red.
        """
        colors = {
            "A": (34, 139, 34),
            "B": (30, 90, 180),
            "C": (180, 160, 0),
            "D": (210, 120, 0),
            "F": (200, 30, 30),
        }
        return colors.get(grade.upper(), (100, 100, 100))
