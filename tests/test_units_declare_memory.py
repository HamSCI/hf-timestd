"""Every service unit says how much memory it may take.

A unit with no cap can take the whole machine; on a station that starves
radiod, and samples go missing while every counter reads clean.  So each
tracked unit carries ``MemoryMax=`` in [Service], or one comment line

    # unbounded: <why this unit needs no cap>

BACKLOG holds the units that had neither on 2026-12-16.  It only shrinks: a new
unit must declare, and a unit that declares must leave the list.
"""
import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SKIP = {"archive", ".git", ".venv", "venv", ".worktrees", "node_modules", "build"}

BACKLOG = frozenset([
    "deploy/systemd/timestd-raw-cleanup.service",
    "scripts/events/systemd/events-orders.service",
    "scripts/events/systemd/events-verify.service",
    "scripts/radiod-loss/radiod-vm-fence.service",
    "systemd/timestd-alert@.service",
    "systemd/timestd-archive.service",
    "systemd/timestd-chrony-monitor.service",
    "systemd/timestd-clock-monitor.service",
    "systemd/timestd-events.service",
    "systemd/timestd-hpps-watchdog.service",
    "systemd/timestd-ionex-download.service",
    "systemd/timestd-iri-update.service",
    "systemd/timestd-pipeline-watchdog.service",
    "systemd/timestd-radiod-monitor.service",
])


def declares_bound(text):
    """True when a unit's text caps its memory or says why it does not."""
    section = None
    for line in map(str.strip, text.splitlines()):
        if re.match(r"# unbounded: \S", line):
            return True
        if line.startswith("["):
            section = line
        m = re.match(r"MemoryMax=(\S+)$", line)
        if m and section == "[Service]" and m.group(1) != "infinity":
            return True
    return False


def unbounded_units(root):
    return {
        str(p.relative_to(root)) for p in root.rglob("*.service")
        if not SKIP & set(p.relative_to(root).parts) and not p.is_symlink()
        and not declares_bound(p.read_text())}


def test_no_new_unit_without_a_memory_bound():
    new = unbounded_units(REPO) - BACKLOG
    assert not new, f"add MemoryMax= or '# unbounded: <reason>' to: {sorted(new)}"


def test_backlog_only_holds_units_that_still_lack_one():
    done = BACKLOG - unbounded_units(REPO)
    assert not done, f"bounded, renamed or gone; drop from BACKLOG: {sorted(done)}"


def test_a_planted_unit_is_caught(tmp_path):
    for name, body in {
            "none": "[Service]\nExecStart=/bin/true\n",
            "infinite": "[Service]\nMemoryMax=infinity\n",
            "wrong-section": "[Unit]\nMemoryMax=1G\n[Service]\n",
            "commented": "[Service]\n#MemoryMax=1G\n",
            "no-reason": "# unbounded:\n[Service]\n",
            "capped": "[Service]\nMemoryMax=256M\n",
            "reasoned": "# unbounded: one short sysctl call\n[Service]\n",
    }.items():
        (tmp_path / f"{name}.service").write_text(body)
    assert unbounded_units(tmp_path) == {
        f"{n}.service"
        for n in ("none", "infinite", "wrong-section", "commented", "no-reason")}
