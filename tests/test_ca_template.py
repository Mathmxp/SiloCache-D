"""Check the SiloCache-D Unraid container template."""

import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = ET.parse(ROOT / "templates" / "silocache-d.xml").getroot()


def test_connection_variables_are_optional_and_key_is_masked():
    fields = {field.get("Target"): field for field in TEMPLATE.findall("Config")}
    for target in ("SILO_URL", "SILO_API_KEY"):
        assert fields[target].get("Type") == "Variable"
        assert fields[target].get("Required") == "false"
        assert not fields[target].get("Default")
    assert fields["SILO_API_KEY"].get("Mask") == "true"


def test_template_uses_the_fork_image_and_its_own_config_mount():
    assert TEMPLATE.findtext("Repository") == "ghcr.io/mathmxp/silocache-d:latest"
    assert TEMPLATE.find("Config[@Target='/config']").get("Default") == "/mnt/user/appdata/silocache-d"


def test_the_change_log_names_the_current_version():
    from core import __version__
    assert TEMPLATE.find("Changes").text.strip().startswith(f"### {__version__} ")
