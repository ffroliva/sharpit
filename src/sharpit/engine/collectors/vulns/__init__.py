"""Vulnerabilities: installed-distribution inventory, CVSS scoring, OSV/EPSS clients and advisory interpretation."""

from sharpit.engine.collectors.vulns.vex import CycloneDxVexFile, VexError, VulnerabilityTriage

__all__ = ["CycloneDxVexFile", "VexError", "VulnerabilityTriage"]
