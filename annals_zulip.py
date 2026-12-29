#!/usr/bin/env python3
"""Post first accepted lean-eval solutions of AnnalsChallenge problems to Zulip.

Each run pulls leanprover/lean-eval-submissions, computes the first accepted
submission for every annals_* problem, and announces the ones it hasn't
announced before. Announced solves are remembered per destination in a state
file, so the script is safe to run from cron.

ZULIP_SITE, ZULIP_CHANNEL, ZULIP_TOPIC, ZULIP_BOT_EMAIL, and ZULIP_API_KEY
come from the environment (e.g. GitHub Actions secrets) or from
~/.config/annals-zulip.env, which an interactive run offers to create.
ZULIP_CHANNEL_2 and ZULIP_TOPIC_2 (then _3, and so on) add more destinations.

Usage:
  annals_zulip.py                   announce new first solves
  annals_zulip.py --all             post the full table of first solves
  annals_zulip.py --mark-announced  record current solves as announced, post nothing
  annals_zulip.py --dry-run         print instead of posting (needs no credentials)
"""

import argparse
import base64
import getpass
import json
import os
import subprocess
import sys
import urllib.parse
import urllib.request
from pathlib import Path

REPO = "https://github.com/leanprover/lean-eval-submissions.git"
ISSUES = "https://github.com/leanprover/lean-eval-submissions/issues"
WORKDIR = Path(os.environ.get("ANNALS_WORKDIR", Path.home() / ".cache" / "annals-zulip"))
CONFIG_PATH = Path.home() / ".config" / "annals-zulip.env"
REQUIRED = ["ZULIP_SITE", "ZULIP_CHANNEL", "ZULIP_TOPIC", "ZULIP_BOT_EMAIL", "ZULIP_API_KEY"]


def load_config(interactive=True):
    """Fill os.environ from the config file, prompting interactively for gaps.

    Real environment variables win over the file. All five settings are
    required to post; a dry run passes interactive=False and makes do with
    whatever happens to be set.
    """
    if CONFIG_PATH.exists():
        for line in CONFIG_PATH.read_text().splitlines():
            line = line.strip().removeprefix("export ")
            if "=" in line and not line.startswith("#"):
                k, _, v = line.partition("=")
                os.environ.setdefault(k.strip(), v.strip().strip('"'))
    missing = [k for k in REQUIRED if not os.environ.get(k)]
    if not missing or not interactive:
        return
    if not sys.stdin.isatty():
        sys.exit(f"missing {', '.join(missing)}; set them in the environment or run once interactively")
    print(f"One-time setup; values are saved to {CONFIG_PATH}.")
    for k in missing:
        label = k.removeprefix("ZULIP_").replace("_", " ").lower()
        v = getpass.getpass(f"{label} (hidden): ") if k == "ZULIP_API_KEY" else input(f"{label}: ")
        os.environ[k] = v.strip()
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    CONFIG_PATH.write_text("".join(f"{k}={os.environ[k]}\n" for k in REQUIRED))
    CONFIG_PATH.chmod(0o600)


def destinations():
    """Every channel and topic to post to, in order.

    ZULIP_CHANNEL/ZULIP_TOPIC is the first; ZULIP_CHANNEL_2/ZULIP_TOPIC_2,
    then _3, and so on add more. A dry run without any configuration falls
    back to a placeholder, which has announced nothing and so shows the full
    table.
    """
    dests = [(os.environ.get("ZULIP_CHANNEL", "(unset)"), os.environ.get("ZULIP_TOPIC", "(unset)"))]
    n = 2
    while (channel := os.environ.get(f"ZULIP_CHANNEL_{n}")) and (topic := os.environ.get(f"ZULIP_TOPIC_{n}")):
        dests.append((channel, topic))
        n += 1
    return dests


def name(dest):
    """How a destination is labelled in the state file and in run output."""
    return f"{dest[0]} > {dest[1]}"


def read_state(path, primary):
    """Announced solves per destination: {"channel > topic": {problem: ref}},
    where ref is the solve's issue number or submission id."""
    if not path.exists():
        return {}
    state = json.loads(path.read_text())
    # Before the tracker posted to more than one topic, the file was a single
    # flat {problem: issue} map. That history belongs to the first destination.
    if any(isinstance(v, int) for v in state.values()):
        return {name(primary): state}
    return state


# The 50 problems of AnnalsChallenge v1.0.0. lean-eval has since added other
# annals_* problems, so the prefix alone does not identify them.
PROBLEMS = frozenset("""
    annals_absolute_profinite_rigidity
    annals_algebraic_integers
    annals_bose_gases
    annals_bounded_multiplicative_functions
    annals_chowla_and_twin_prime_over_fq_t
    annals_conjecture_of_marton
    annals_dirichlet_weyl_bound
    annals_duffin_schaeffer_conjecture
    annals_enumerating_number_fields
    annals_equiangular_lines_fixed_angle
    annals_erdos_faber_lovasz_conjecture
    annals_erdos_supersingular_primes
    annals_finite_time_singularity
    annals_flat_littlewood_poly
    annals_fractal_uncertainty
    annals_fractional_expectation_thresholds
    annals_good_lt_codes
    annals_hasse_principle_random_fano
    annals_hessian_estimates
    annals_improved_bounds_sunflower_lemma
    annals_inscribed_rectangles
    annals_integer_multiplication
    annals_large_value_estimates
    annals_linear_subspaces
    annals_local_global_apollonian_circle_packings
    annals_lorentzian_polynomials
    annals_mckay_conjecture
    annals_motivic_invariants
    annals_on_approximation_of_reals
    annals_on_coherence_of_one_relator_groups
    annals_on_property_t
    annals_optimal_moebius
    annals_periodic_tiling_conjecture
    annals_pointwise_ergodic_theorems
    annals_pseudorandom_grassmann
    annals_rademacher_enflo_type
    annals_random_bernoulli_matrices
    annals_rectangular_peg_problem
    annals_reverse_minkowski
    annals_simplicity_conjecture
    annals_spread_of_a_finite_group
    annals_supremum_of_selector_processes
    annals_symplectic_monodromy
    annals_ulam
    annals_uniform_mordell_lang
    annals_unit_conjecture
    annals_van_der_waerden_conjecture
    annals_viscosity_solutions
    annals_wilkies_conjecture
    annals_zagier_hoffman_positive_char
""".split())

# One AnnalsChallenge theorem predates the Aug 2026 import under an
# unprefixed id; a solve of either problem settles the same target.
ALIASES = {"duffin_schaeffer": "annals_duffin_schaeffer_conjecture"}

# A one-off gag for the Formal Landmarks channel: the announcement that
# carries the 27th solve opens with a fake-out before the usual message.
GAG_CHANNEL = "Formal Landmarks"
GAG_POSITION = 27
GAG = ("I have stopped the count on special request. Nah just kidding."
       " The singularity takeover is incoming, and here's the 27th:")


def target(pid):
    pid = ALIASES.get(pid, pid)
    return pid if pid in PROBLEMS else None


def sync_repo() -> Path:
    repo = WORKDIR / "lean-eval-submissions"
    if repo.exists():
        subprocess.run(["git", "-C", str(repo), "pull", "-q"], check=True)
    else:
        WORKDIR.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "clone", "-q", "--depth", "1", REPO, str(repo)], check=True)
    return repo


class Unsupported(Exception):
    """A results file the parser doesn't understand yet."""


def source_url(submission):
    """Where a v2 submission's source can be read, or None while it is private."""
    if not submission["public"]:
        return None
    host = "gist.github.com" if submission["kind"] == "gist" else "github.com"
    path = "" if submission["kind"] == "gist" else "/tree"
    return f"https://{host}/{submission['repo']}{path}/{submission['ref']}"


def records(data):
    """Every submission in a results file as a dict.

    Keys: pid, solved_at, model, and how the submission came in: issue (a
    GitHub issue number, or None) and submission_id (the submission
    service's UUIDv7, or None), exactly one of which is set; ref is whichever
    it is, and source is a URL for the accepted source when it is public.

    Upstream moved from schema 1 (per-model nesting, GitHub-issue intake
    only) to schema 2 (flat append-only list, docs/results-schema-v2.md
    there), whose intake is either an issue or the submission service.
    Raises Unsupported for any other version or intake kind.
    """
    v = data.get("schema_version")
    if v == 1:
        for model, probs in data["solved"].items():
            for pid, rec in probs.items():
                yield {"pid": pid, "solved_at": rec["solved_at"], "model": model,
                       "issue": rec["issue_number"], "submission_id": None,
                       "ref": rec["issue_number"], "source": None}
    elif v == 2:
        for rec in data["results"]:
            intake = rec["intake"]
            if intake["kind"] == "issue":
                issue, sid = intake["issue_number"], None
            elif intake["kind"] == "server":
                issue, sid = None, intake["submission_id"]
            else:
                raise Unsupported(f"{rec['problem_id']}: unknown intake kind {intake['kind']!r}")
            yield {"pid": rec["problem_id"], "solved_at": rec["accepted_at"],
                   "model": rec["declared_model"], "issue": issue, "submission_id": sid,
                   "ref": issue if sid is None else sid, "source": source_url(rec["submission"])}
    else:
        raise Unsupported(f"unexpected schema_version {v}")


def order_key(rec):
    """Sort key for solves: earliest first; at the same instant, issue
    intakes by issue number, then service intakes by submission id (a
    UUIDv7, so also chronological)."""
    return rec["solved_at"], rec["issue"] is None, rec["ref"]


def first_solves(repo: Path):
    """Earliest accepted submission per AnnalsChallenge target (see order_key
    for tie-breaking), plus the files the parser had to skip.

    A skipped file may hold an unseen first solve, so on any skip the caller
    must withhold announcements rather than risk crowning the wrong solver.
    """
    best, skipped = {}, []
    for f in sorted((repo / "results").glob("*.json")):
        data = json.loads(f.read_text())
        try:
            recs = list(records(data))
        except Unsupported as e:
            skipped.append(f"{f.name}: {e}")
            continue
        for rec in recs:
            t = target(rec["pid"])
            if t is None:
                continue
            if t not in best or order_key(rec) < order_key(best[t]):
                best[t] = {**rec, "user": data["user"]}
    return best, skipped


def line(n, t, rec):
    via = f" (via `{rec['pid']}`)" if rec["pid"] != t else ""
    if rec["issue"] is not None:
        where = f"[#{rec['issue']}]({ISSUES}/{rec['issue']})"
    else:
        # Submission-service intake: no issue to point at, so point at the
        # accepted source if it is public, as the leaderboard does.
        label = f"submission {rec['submission_id'][:8]}"
        where = f"[{label}]({rec['source']})" if rec["source"] else f"{label} (source private)"
    return (
        f"{n}. `{t}`{via}: {where}"
        f" — {rec['model']} ({rec['user']}), {rec['solved_at'].replace('T', ' ').replace('Z', ' UTC')}"
    )


def post(content: str, channel: str, topic: str):
    site = os.environ["ZULIP_SITE"].rstrip("/")
    auth = f"{os.environ['ZULIP_BOT_EMAIL']}:{os.environ['ZULIP_API_KEY']}"
    body = urllib.parse.urlencode({
        "type": "stream",
        "to": channel,
        "topic": topic,
        "content": content,
    }).encode()
    req = urllib.request.Request(f"{site}/api/v1/messages", data=body)
    req.add_header("Authorization", "Basic " + base64.b64encode(auth.encode()).decode())
    with urllib.request.urlopen(req, timeout=30) as r:
        resp = json.load(r)
    if resp.get("result") != "success":
        sys.exit(f"Zulip rejected the message: {resp}")


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--all", action="store_true", help="post the full table, not just new solves")
    ap.add_argument("--mark-announced", action="store_true",
                    help="record current solves as announced without posting")
    ap.add_argument("--dry-run", action="store_true", help="print instead of posting")
    args = ap.parse_args()

    load_config(interactive=not args.dry_run)
    dests = destinations()
    solves, skipped = first_solves(sync_repo())
    state_path = WORKDIR / "state.json"
    state = read_state(state_path, dests[0])

    # Upstream data the parser can't read yet: hold announcements (the
    # unreadable part may contain the true first solve, and a wrong
    # announcement would stick), tell the primary topic once per distinct
    # breakage, and fail the run until the parser is taught the new format.
    if skipped:
        if state.get("skipped alert") != skipped:
            content = ("⚠️ I can't read part of the upstream results data, so announcements "
                       "are on hold until my parser is updated:\n"
                       + "\n".join(f"- `{s}`" for s in skipped))
            if run_id := os.environ.get("GITHUB_RUN_ID"):
                content += f"\n[failing run](https://github.com/{os.environ['GITHUB_REPOSITORY']}/actions/runs/{run_id})"
            if args.dry_run:
                print(f"[{name(dests[0])}]\n{content}")
            else:
                post(content, *dests[0])
                state["skipped alert"] = skipped
                state_path.write_text(json.dumps(state, indent=1, sort_keys=True))
        sys.exit("\n".join(skipped))
    if not args.dry_run and state.pop("skipped alert", None) is not None:
        # Breakage fixed; a later one should alert afresh.
        state_path.write_text(json.dumps(state, indent=1, sort_keys=True))

    if args.mark_announced:
        for d in dests:
            state[name(d)] = {p: solves[p]["ref"] for p in solves}
        state_path.write_text(json.dumps(state, indent=1, sort_keys=True))
        print(f"marked {len(solves)} solves as announced for {len(dests)} destination(s); nothing posted")
        return

    count = f"{len(solves)}/{len(PROBLEMS)}"
    # Number by position in the overall solve order, so an announcement of the
    # 15th solve says 15 rather than restarting at 1.
    order = sorted(solves, key=lambda p: order_key(solves[p]))
    position = {p: i for i, p in enumerate(order, 1)}

    posted = False
    for d in dests:
        announced = state.get(name(d))
        # A destination the state file has never heard of is caught up with the
        # full table, so adding one posts the backlog once and new solves after.
        full = args.all or announced is None
        if full:
            rows = dict(solves)
            header = f"First accepted submission per solved AnnalsChallenge problem ({count}):"
        else:
            rows = {p: r for p, r in solves.items() if p not in announced}
            plural = "s" if len(rows) > 1 else ""
            header = f"New AnnalsChallenge first solve{plural} ({count} now solved):"
        if not rows:
            if args.dry_run:
                print(f"[{name(d)}] nothing new")
            continue
        content = "\n".join([header] + [line(position[p], p, rows[p]) for p in order if p in rows])
        # The gag lands on the announcement of the 27th solve only; a full
        # table isn't "here's the 27th", so it stays plain.
        if not full and d[0] == GAG_CHANNEL and any(position[p] == GAG_POSITION for p in rows):
            content = f"{GAG}\n\n{content}"
        if args.dry_run:
            print(f"[{name(d)}]\n{content}")
            continue
        post(content, *d)
        state[name(d)] = {**(announced or {}), **{p: rows[p]["ref"] for p in rows}}
        posted = True
        print(f"posted {len(rows)} solve(s) to {name(d)}")
    if posted:
        state_path.write_text(json.dumps(state, indent=1, sort_keys=True))


if __name__ == "__main__":
    main()
