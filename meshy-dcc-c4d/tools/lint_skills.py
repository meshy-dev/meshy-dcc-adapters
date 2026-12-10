from pathlib import Path

from meshy_dcc_core import validate_skill

package = Path(__file__).parents[1] / "src" / "meshy_dcc_c4d"
# Headless c4dpy skills, and the skill of the Cinema 4D GUI instance.
skill_roots = (package / "skills", package / "gui" / "skills")
reports = [
    validate_skill(str(path)) for root in skill_roots for path in root.iterdir() if path.is_dir()
]
assert all(report.is_clean for report in reports), [report.issues for report in reports]
print(f"validated {len(reports)} bundled skills")
