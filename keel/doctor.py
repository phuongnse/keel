"""`keel doctor`: how a repository and its settings on GitHub must be set up for Keel, and how to
put right what is not, and what a person's machine lacks. It changes nothing."""

from __future__ import annotations

import json
import re
import shlex
import shutil
from pathlib import Path

from . import RUNNERS, __version__
from .agent import program_path
from .checks import run_command, this_system
from .config import (
    CONFIG_PATH,
    ConfigError,
    agent_secret_names,
    default_config,
    load,
    stage_settings,
    wrong_version,
)
from .github import GitHubError, app_login
from .runner import STATUSES, unheld_statuses
from .runtimes import RUNTIMES
from .scaffold import WORKFLOW_PATH

OK = "OK"
FAIL = "FAIL"  # Keel does not work, or does not hold its promise, without it
RECOMMENDED = "RECOMMENDED"
CHECK = "CHECK"  # nothing here can see whether it is so, only a person can

# Beside this program in a checkout of Keel. An installed program comes without them.
SKILLS = Path(__file__).resolve().parent.parent / "skills"

# The actions of others that Keel's workflows and actions use.
USED_ACTIONS = (
    "actions/cache",
    "actions/cache/restore",
    "actions/checkout",
    "actions/create-github-app-token",
    "actions/download-artifact",
    "actions/setup-python",
    "actions/upload-artifact",
)
# Of `merge_method`: the repository's setting, its name on GitHub and the option of `gh`.
METHOD_SETTINGS = {
    "squash": ("allow_squash_merge", "Allow squash merging", "--enable-squash-merge"),
    "merge": ("allow_merge_commit", "Allow merge commits", "--enable-merge-commit"),
    "rebase": ("allow_rebase_merge", "Allow rebase merging", "--enable-rebase-merge"),
}
# Rules that keep the default branch, beside those that hold back what was not verified.
SAFETY_RULES = {"non_fast_forward": "force pushes", "deletion": "deletion"}
ADMIN_ROLE = 5  # GitHub's id of the repository role "admin"


def _line(error: Exception) -> str:
    """An error as part of a finding, which is one line."""
    return " ".join(str(error).split())


def doctor(root: Path, connect) -> list[tuple[str, str]]:
    """What there is to say about the repository at `root`: each finding's level and text.
    `connect` gives a client for its repository on GitHub."""
    if not (root / CONFIG_PATH).is_file():
        return [(FAIL, f"{CONFIG_PATH} is missing: run `keel init`")]
    try:
        cfg = load(root)
    except ValueError as exc:
        return [(FAIL, f"{_line(exc)}: correct it in that file")]
    findings = [(OK, f"{CONFIG_PATH} is valid"), *_machine(root, cfg), *_checks(cfg)]
    if cfg["accept"]["gate"] != "github" and not (root / WORKFLOW_PATH).is_file():
        why = f"`accept.gate` is not `github`, and there is no {WORKFLOW_PATH}"
        return [
            *findings,
            (OK, f"Keel does not run on GitHub here, so nothing there counts: {why}"),
        ]
    findings += _workflow(root, cfg)
    try:
        gh = connect()
        repo = gh.settings()
    except (ConfigError, GitHubError) as exc:
        why = f"GitHub could not be asked about the repository: {_line(exc)}"
        return [*findings, (FAIL, f"{why}; `gh auth status` shows the login")]
    remote = _Remote(gh, cfg, repo)
    remote.secrets()
    remote.actions()
    remote.labels()
    app = remote.app()
    remote.merging()
    remote.rules(app)
    return [*findings, *remote.findings]


def _machine(root: Path, cfg: dict):
    """What this machine lacks, such as after the repository was cloned on a new one."""
    if not shutil.which("git"):
        yield FAIL, "this machine has no git: install it"
        return
    bash = run_command("true", root, 1)
    if not bash["passed"]:
        yield FAIL, f"this machine cannot run the checks: {bash['output']}"
        return
    reviewer = RUNTIMES[stage_settings(cfg, "review")["agent"]["runtime"]].program
    if shutil.which(reviewer, path=program_path()):
        yield OK, f"this machine has `{reviewer}`, which reviews for `keel local`"
    else:
        yield RECOMMENDED, f"`keel local` needs `{reviewer}` for its review: install it and sign in"
    # Every agent looks for skills in a place of its own.
    use = "set up your coding agent to use them, in the way that it reads skills"
    if (SKILLS / "local-work" / "SKILL.md").is_file():
        skills = f"the skills for working with Keel, which this machine has in {SKILLS}"
        yield CHECK, f"nothing here sees whether your coding agent uses {skills}: {use}"
    else:
        where = f"the folder `skills` of https://github.com/phuongnse/keel at v{__version__}"
        yield RECOMMENDED, f"this Keel has no skills beside it: get {where}, and {use}"
    for tool in cfg["tools"]:
        if this_system() not in tool.get("systems", RUNNERS):
            continue
        name = tool["name"]
        # Just as a check runs, so that it finds what a check would find.
        if run_command(tool.get("run") or f"command -v {name}", root, 1)["passed"]:
            yield OK, f"this machine has {name}"
        else:
            yield FAIL, f"the checks do not find {name} on this machine: {tool['install']}"


def _checks(cfg: dict):
    """What the settings lack wherever Keel runs."""
    if cfg["checks"]:
        yield OK, f"{len(cfg['checks'])} check(s) configured"
    else:
        yield FAIL, f"no checks configured yet: add one to `checks` in {CONFIG_PATH}"
    if wrong_version(cfg):
        yield RECOMMENDED, f"{wrong_version(cfg)}: write the version that every host runs"


def _workflow(root: Path, cfg: dict):
    """What the files of the repository lack for Keel on GitHub."""
    workflow = root / WORKFLOW_PATH
    if workflow.is_file():
        yield OK, f"{WORKFLOW_PATH} exists"
        yield _version(workflow.read_text(encoding="utf-8"))
    else:
        yield FAIL, f"{WORKFLOW_PATH} is missing: run `keel init`"

    slug = cfg["hosts"]["github"]["app"]
    if slug:
        yield OK, f"hosts.github.app = {slug}"
    else:
        yield (
            FAIL,
            f"hosts.github.app is not set: create the App under Settings > Developer settings > "
            f"GitHub Apps, and set `hosts.github.app` in {CONFIG_PATH} to the name in its URL",
        )

    if cfg["setup"] and not cfg["hosts"]["github"]["cache"]["paths"]:
        yield (
            RECOMMENDED,
            f"{CONFIG_PATH} has `setup` and no `hosts.github.cache`: set its `paths` and "
            "`key_files` to restore what `setup` downloads",
        )


def _version(workflow: str) -> tuple[str, str]:
    """Whether the workflow runs the Keel that says this."""
    pattern = r"^ *(?:- )?(?:uses: +phuongnse/keel/\S+@|keel_ref: +)([^\s#]+)"
    refs = sorted({ref.strip("\"'") for ref in re.findall(pattern, workflow, re.M)})
    tag = f"v{__version__}"
    if refs == [tag]:
        return OK, f"{WORKFLOW_PATH} runs Keel {tag}, the version of this `keel`"
    if len(refs) == 1 and re.fullmatch(r"[0-9a-f]{40}", refs[0]):
        return (
            RECOMMENDED,
            f"{WORKFLOW_PATH} names a commit of Keel, whose version cannot be told from here: "
            f"compare it with the commit of the tag {tag}",
        )
    return (
        RECOMMENDED,
        f"{WORKFLOW_PATH} names {', '.join(refs) or 'no version of Keel'}, and this `keel` is "
        f"{tag}: write {tag} in both `uses:` lines of Keel and in `keel_ref`",
    )


def ruleset_body(name: str, types: list[str], statuses: list[str], app: int | None) -> dict:
    """A ruleset for the default branch with the rules of these types, which an administrator
    passes only through a pull request."""
    source = app or "<App ID>"
    parameters = {
        "pull_request": {
            "required_approving_review_count": 0,
            "dismiss_stale_reviews_on_push": False,
            "require_code_owner_review": False,
            "require_last_push_approval": False,
            "required_review_thread_resolution": False,
        },
        "required_status_checks": {
            "strict_required_status_checks_policy": False,
            "required_status_checks": [
                {"context": status, "integration_id": source} for status in statuses
            ],
        },
    }
    admin = {"actor_type": "RepositoryRole", "actor_id": ADMIN_ROLE, "bypass_mode": "pull_request"}
    return {
        "name": name,
        "target": "branch",
        "enforcement": "active",
        "conditions": {"ref_name": {"include": ["~DEFAULT_BRANCH"], "exclude": []}},
        "bypass_actors": [admin],
        "rules": [
            {"type": kind, **({"parameters": parameters[kind]} if kind in parameters else {})}
            for kind in types
        ],
    }


class _Remote:
    """The findings about the repository on GitHub."""

    def __init__(self, gh, cfg: dict, repo: dict):
        self.gh, self.cfg, self.repo = gh, cfg, repo
        self.url = f"https://github.com/{gh.repository}"
        self.rulesets = f"Settings > Rules > Rulesets ({self.url}/settings/rules)"
        # The level of what `accept.auto` cannot do without.
        self.gate = FAIL if cfg["accept"]["auto"] else RECOMMENDED
        self.findings: list[tuple[str, str]] = []

    def say(self, level: str, text: str) -> None:
        self.findings.append((level, text))

    def unseen(self, level: str, what: str, where: str, why: str = "") -> None:
        why = f" ({why})" if why else ""
        self.say(level, f"this login cannot see {what}{why}: look at {where}")

    def ask(self, question, level: str, what: str, where: str):
        """GitHub's answer to `question`, or None after saying that this login cannot see it."""
        try:
            return question()
        except GitHubError as exc:
            self.unseen(level, what, where, _line(exc))
            return None

    def secrets(self) -> None:
        where = f"Settings > Secrets and variables > Actions ({self.url}/settings/secrets/actions)"
        needed = ["KEEL_APP_ID", "KEEL_APP_PRIVATE_KEY", *agent_secret_names(self.cfg)]
        what = f"whether the secrets {', '.join(needed)} exist"
        found = self.ask(self.gh.secret_names, FAIL, what, where)
        if found is None:
            return
        missing = [name for name in needed if name not in found]
        present = [name for name in needed if name in found]
        if missing and (self.repo.get("owner") or {}).get("type") == "Organization":
            what = f"whether the organization shares the secrets {', '.join(missing)}"
            shared = self.ask(lambda: self.gh.secret_names(shared=True), FAIL, what, where)
            if shared is None:
                missing = []
            else:
                present += [name for name in missing if name in shared]
                missing = [name for name in missing if name not in shared]
        if present:
            self.say(OK, f"the repository has the secrets {', '.join(present)}")
        for name in missing:
            command = f"gh secret set {name} -R {self.gh.repository}"
            if name == "KEEL_APP_PRIVATE_KEY":
                command = f"`{command} < key.pem`, where key.pem is the App's private key file"
            else:
                command = f"`{command}`"
            self.say(FAIL, f"the secret {name} is missing: add it under {where}, or run {command}")

    def actions(self) -> None:
        where = f"Settings > Actions > General ({self.url}/settings/actions)"
        what = "whether Actions are on and what they may run"
        found = self.ask(self.gh.actions_permissions, FAIL, what, where)
        if found is None:
            return
        enabled = found.get("enabled")
        if enabled is None:
            self.unseen(FAIL, what, where)
            return
        if not enabled:
            path = f"repos/{self.gh.repository}/actions/permissions"
            self.say(
                FAIL,
                f"Actions are off: allow them under {where}, or run "
                f"`gh api -X PUT {path} -F enabled=true`",
            )
            return
        self.say(OK, "Actions are on")
        uses = f"`phuongnse/keel/*` and these by GitHub: {', '.join(USED_ACTIONS)}"
        allowed = found.get("allowed_actions")
        if allowed in ("selected", "local_only"):
            kind = "selected" if allowed == "selected" else "local"
            self.say(
                RECOMMENDED,
                f"Actions are limited to {kind} ones, and Keel uses {uses}; allow these under "
                f"{where}",
            )
        if found.get("sha_pinning_required"):
            self.say(
                RECOMMENDED,
                f"Actions must be pinned to a full commit, and Keel uses {uses}; turn that off "
                f"under {where}, or name Keel by a commit in {WORKFLOW_PATH}",
            )

    def labels(self) -> None:
        """A label that only the settings know holds nothing back, and nobody would notice."""
        host = self.cfg["hosts"]["github"]
        # Keel gives its own ones, and GitHub creates them with the first issue that has one.
        own = default_config()["hosts"]["github"]["priority"]
        named = dict.fromkeys([*host["labels"], *host["priority"]])
        needed = [name for name in named if name not in own]
        if not needed:
            return
        where = f"Issues > Labels ({self.url}/labels)"
        what = f"whether the labels {', '.join(needed)} exist"
        found = self.ask(self.gh.labels, FAIL, what, where)
        if found is None:
            return
        present = [name for name in needed if name in found]
        if present:
            self.say(OK, f"the repository has the labels {', '.join(present)}")
        same = {name.casefold(): name for name in found}
        for name in needed:
            if name in found:
                continue
            level = FAIL if host["labels"].get(name, {}).get("hold") else RECOMMENDED
            other = same.get(name.casefold())
            if other:
                text = f"the label {name} is {other} on GitHub: write it so in {CONFIG_PATH}"
                self.say(level, text)
                continue
            command = f"gh label create {shlex.quote(name)} -R {self.gh.repository}"
            self.say(
                level,
                f"the label {name} of {CONFIG_PATH} does not exist, so it has no effect: correct "
                f"its name there, or run `{command} --description '<when to use it>'`",
            )

    def app(self) -> int | None:
        """The id of Keel's App, when this login can see it."""
        slug = self.cfg["hosts"]["github"]["app"]
        found = None
        if slug:
            try:
                found = self.gh.app(slug)
            except GitHubError:
                self.private_app(slug)
        self.say(
            CHECK,
            "Keel's App needs read and write access to Actions, Commit statuses, Contents, Issues "
            "and Pull requests, and read access to Checks; this login cannot see what it was "
            f"granted: look at {self.url}/settings/installations",
        )
        return (found or {}).get("id")

    def private_app(self, slug: str) -> None:
        """What there is to say of an App that GitHub does not show. It hides a private App also
        from its owner's login, but not the App's bot, so a right name must not look wrong."""
        where = "Settings > Developer settings > GitHub Apps"
        try:
            self.gh.user(app_login(self.cfg))
        except GitHubError as exc:
            self.say(
                FAIL,
                f"this login finds no App `{slug}` ({_line(exc)}): check `hosts.github.app` "
                f"against the name in the App's URL under {where}",
            )
        else:
            self.say(
                CHECK,
                f"the App `{slug}` exists; it is private, so this login cannot see its ID: compare "
                f"the one that the rules name with the ID under {where}",
            )

    def switch(self, key: str, level: str, fine: str, name: str, option: str, why="") -> None:
        """A setting of the repository that must be on."""
        where = f"Settings > General ({self.url}/settings)"
        value = self.repo.get(key)
        if value:
            self.say(OK, fine)
        elif value is None:
            self.unseen(level, f"whether {fine}", f"*{name}* under {where}")
        else:
            command = f"gh repo edit {self.gh.repository} {option}"
            self.say(level, f"*{name}* is off{why}: turn it on under {where}, or run `{command}`")

    def merging(self) -> None:
        self.switch(
            "allow_auto_merge",
            self.gate,
            "the repository allows auto-merge",
            "Allow auto-merge",
            "--enable-auto-merge",
        )
        method = self.cfg["hosts"]["github"]["merge_method"]
        key, name, option = METHOD_SETTINGS[method]
        self.switch(key, self.gate, f"the repository allows the {method} method", name, option)
        self.switch(
            "delete_branch_on_merge",
            RECOMMENDED,
            "GitHub deletes a branch once it is merged",
            "Automatically delete head branches",
            "--delete-branch-on-merge",
            why=", so the branches of Keel pile up",
        )

    def link(self, ruleset: dict) -> str:
        html = (ruleset.get("_links") or {}).get("html") or {}
        return html.get("href") or self.rulesets

    def links(self, rules: list[dict]) -> str:
        """Where the rulesets of these rules are."""
        found = []
        for number in dict.fromkeys(rule["ruleset_id"] for rule in rules):
            try:
                found.append(self.link(self.gh.ruleset(number)))
            except GitHubError:
                found.append(self.rulesets)
        return " and ".join(dict.fromkeys(found))

    def sources(self, rules: list[dict]) -> str:
        """The IDs of the Apps from which these rules take Keel's results."""
        found = {
            str(check["integration_id"])
            for rule in rules
            if rule["type"] == "required_status_checks"
            for check in rule["parameters"]["required_status_checks"]
            if check["context"] in STATUSES and check.get("integration_id")
        }
        return " or ".join(sorted(found))

    def command(self, body: dict) -> str:
        """The command that creates a ruleset, the same in bash and PowerShell."""
        text = json.dumps(body, separators=(",", ":")).replace('"<App ID>"', "<App ID>")
        return f"`echo '{text}' | gh api repos/{self.gh.repository}/rulesets --input -`"

    def rules(self, app: int | None) -> None:
        """What the rules of the default branch let in, and who may pass them."""
        branch = self.repo["default_branch"]
        what = f"the rules of `{branch}`"
        rules = self.ask(lambda: self.gh.rules(branch), self.gate, what, self.rulesets)
        if rules is None:
            return
        types = {rule["type"] for rule in rules}
        lacking, others = unheld_statuses(rules, app)

        missing = []
        needs = []
        if "pull_request" in types:
            self.say(OK, f"the rules of `{branch}` require a pull request")
        else:
            missing.append("pull_request")
            needs.append("a pull request")
        # A new ruleset can require what is lacking. Beside a ruleset that names another App, it
        # would block every merge, so that one is changed instead.
        if others:
            wrong = [rule for found in others.values() for rule in found]
            self.say(
                self.gate,
                f"the rules of `{branch}` take {' and '.join(others)} from another source than "
                f"Keel's App: set the source to Keel's App in {self.links(wrong)}",
            )
        elif not lacking:
            source = "Keel's App" if app else f"the App with the ID {self.sources(rules)}"
            self.say(OK, f"the rules of `{branch}` require {' and '.join(STATUSES)} from {source}")
        if lacking:
            missing.append("required_status_checks")
            needs.append(f"{' and '.join(lacking)} from Keel's App")

        unsafe = [kind for kind in SAFETY_RULES if kind not in types]
        if missing:
            # GitHub refuses a second ruleset of the same name, so each is named after what it adds.
            adds = [*(["a pull request"] if "pull_request" in missing else []), *lacking]
            name = f"Keel: require {', '.join(adds)}"
            body = ruleset_body(name, [*missing, *unsafe], lacking, app)
            text = (
                f"the rules of `{branch}` do not require {', nor '.join(needs)}: add a ruleset "
                f"under {self.rulesets}, or run {self.command(body)}"
            )
            if lacking and not app:
                text += (
                    ", with the App's ID from Settings > Developer settings > GitHub Apps in place "
                    "of <App ID>"
                )
            self.say(self.gate, text)
        if unsafe:
            stops = " and ".join(SAFETY_RULES[kind] for kind in unsafe)
            if missing:
                how = "the ruleset command above does that too"
            else:
                body = ruleset_body(f"Keel: stop {stops}", unsafe, [], app)
                how = f"add a ruleset under {self.rulesets}, or run {self.command(body)}"
            self.say(RECOMMENDED, f"the rules of `{branch}` do not stop {stops}: {how}")
        else:
            self.say(OK, f"the rules of `{branch}` stop force pushes and deletion")

        gate = [
            rule
            for rule in rules
            if rule["type"] == "pull_request"
            or rule["type"] == "required_status_checks"
            and any(
                check["context"] in STATUSES
                for check in rule["parameters"]["required_status_checks"]
            )
        ]
        self.merge_methods(branch, gate)
        self.bypass(gate)

    def merge_methods(self, branch: str, gate: list[dict]) -> None:
        method = self.cfg["hosts"]["github"]["merge_method"]
        refusing = [
            rule
            for rule in gate
            if rule["type"] == "pull_request"
            and method not in (rule.get("parameters", {}).get("allowed_merge_methods") or [method])
        ]
        if refusing:
            self.say(
                self.gate,
                f"the rules of `{branch}` do not allow the {method} method of "
                f"`hosts.github.merge_method`: "
                f"allow it in {self.links(refusing)}",
            )

    def bypass(self, gate: list[dict]) -> None:
        """Whether an administrator, and only through a pull request, may pass each ruleset that
        holds back what was not verified."""
        for number in dict.fromkeys(rule["ruleset_id"] for rule in gate):
            what = f"who may pass ruleset {number}"
            found = self.ask(
                lambda number=number: self.gh.ruleset(number), RECOMMENDED, what, self.rulesets
            )
            if found is None:
                continue
            name = f"the ruleset `{found.get('name', number)}`"
            actors = found.get("bypass_actors")
            if actors is None:
                self.unseen(RECOMMENDED, f"who may pass {name}", self.link(found))
                continue
            admins = [
                actor
                for actor in actors
                if actor.get("actor_type") == "OrganizationAdmin"
                or actor.get("actor_type") == "RepositoryRole"
                and actor.get("actor_id") == ADMIN_ROLE
            ]
            if not admins:
                self.say(
                    RECOMMENDED,
                    f"no administrator may pass {name} for a change that Keel cannot verify: add "
                    "the Repository admin role to its bypass list, for pull requests only, in "
                    f"{self.link(found)}",
                )
            elif any(actor.get("bypass_mode") != "pull_request" for actor in admins):
                self.say(
                    RECOMMENDED,
                    f"an administrator may pass {name} without a pull request: set the bypass to "
                    f"pull requests only in {self.link(found)}",
                )
            else:
                self.say(OK, f"an administrator passes {name} only through a pull request")
