#!/usr/bin/env python3
import argparse
import datetime
import hashlib
import os
import sys
import subprocess
import tempfile
import time
import collections
import importlib.resources
from importlib.metadata import version as get_version, PackageNotFoundError
import json
import shutil
from dataclasses import dataclass, field
import shlex
import re
from pathlib import Path


def get_enterpod_version():
    try:
        return get_version("enterpod")
    except PackageNotFoundError:
        return "unknown"


def run_with_spinner(label, cmd_args, verbose=False):
    """Executes a command showing a spinner with context or streaming output directly."""
    if verbose:
        print(f"{label}...")
        subprocess.run(cmd_args, check=True)
        return

    # simple terminal spinner implementation
    spin_chars = ['⠋', '⠙', '⠹', '⠸', '⠼', '⠴', '⠦', '⠧', '⠇', '⠏']
    print(f"  ⠋ {label}", end="\r", flush=True)

    with tempfile.NamedTemporaryFile(mode='w+', delete=True) as log_file:
        process = subprocess.Popen(cmd_args, stdout=log_file, stderr=subprocess.STDOUT)

        tail = collections.deque(maxlen=20)
        step_label = label
        idx = 0
        while process.poll() is None:
            for line in iter(log_file.readline, ''):
                tail.append(line)
                if "STEP " in line:
                    step_label = line.strip()[:60]
            print(f"  {spin_chars[idx]} {step_label:<70}", end="\r", flush=True)
            idx = (idx + 1) % len(spin_chars)
            time.sleep(0.1)

        # Read all remaining output after process exits
        log_file.flush()
        log_file.seek(0)
        all_lines = log_file.readlines()

        if process.returncode == 0:
            print(f"  ✓ {label} — done." + " " * 30)
        else:
            print(f"  ✗ {label} — failed!" + " " * 30)
            print("\nLast 20 lines of output:")
            print("".join(all_lines[-20:]))
            sys.exit(1)


@dataclass
class ContainerfileInfo:
    """Containerfile metadata"""
    path: str
    template_source: str = ""
    generated_on: datetime.datetime | None = None
    cmd: list[str] = field(default_factory=lambda: ["/bin/bash"])
    copy_dirs: list = field(default_factory=list)
    volumes: list = field(default_factory=list)

    @classmethod
    def load(cls, path):
        info = cls(path=path)
        if not os.path.exists(path):
            return info
        with open(path, 'r') as f:
            lines = iter(f)
            for line in lines:
                line = line.strip()
                if line.startswith("# Template Source:"):
                    info.template_source = line[len("# Template Source:"):].strip()
                elif line.startswith("# Generated on:"):
                    raw = line[len("# Generated on:"):].strip()
                    try:
                        info.generated_on = datetime.datetime.strptime(raw[:-6], "%a, %d %b %Y %H:%M:%S")
                    except Exception:  # noqa: BLE001, S110
                        pass
                elif line.startswith("# enterpod: copy-dirs"):
                    info.copy_dirs = line[len("# enterpod: copy-dirs"):].split()
                elif line.startswith("# enterpod: volumes"):
                    info.volumes = line[len("# enterpod: volumes"):].split()
                elif line.upper().startswith("CMD "):
                    raw = line[4:].strip()
                    # handle trailing backslash
                    while raw.rstrip().endswith("\\"):
                        raw = raw.rstrip()[:-1].rstrip()
                        nxt = next(lines, None)
                        if nxt is None:
                            break
                        raw += " " + nxt.strip()
                    raw = raw.strip()
                    if raw.startswith("[") and raw.endswith("]"):
                        try:
                            info.cmd = json.loads(raw)
                        except json.JSONDecodeError:
                            # Fallback if malformed
                            info.cmd = shlex.split(raw)
                    else:
                        # Shell form: splits string into a list of arguments safely
                        info.cmd = shlex.split(raw)
        return info


def check_podman_installed():
    if shutil.which("podman") is None:
        print("Error: podman is not installed.")
        sys.exit(1)


def get_sha256(filepath):
    if not os.path.exists(filepath):
        return ""
    hasher = hashlib.sha256()
    with open(filepath, 'rb') as f:
        for chunk in iter(lambda: f.read(65536), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def get_container_running(name):
    res = subprocess.run(["podman", "inspect", "--format", "{{.State.Running}}", name], capture_output=True, text=True)
    return res.returncode == 0 and res.stdout.strip().lower() == "true"

def copy_dirs(container_home, home_dir, dirs):
    for userpath in dirs:
        src = os.path.join(home_dir, userpath)
        dest = f"{container_home}/{userpath}"
        if os.path.isdir(src):
            shutil.copytree(src, dest, dirs_exist_ok=True)
        elif os.path.isfile(src):
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            shutil.copy2(src, dest)


def exec_into_container(container_name, project_name, cf_info, cmd_override=None):
    """Replace process with interactive shell inside the container."""
    username = os.getlogin() if sys.platform != "win32" else "dev"
    cmd = cmd_override if cmd_override is not None else cf_info.cmd
    os.execvp("podman", ["podman", "exec", "-it", "-w", f"/home/{username}/{project_name}", container_name, *cmd])


def write_checksums(checksums_file, template_path, script_path, env_vars, containerfile_path):
    os.makedirs(os.path.dirname(checksums_file), exist_ok=True)
    # Preserve existing preference entries
    existing = read_checksums(checksums_file)
    env_hash = hashlib.sha256(";".join(sorted(env_vars)).encode()).hexdigest()
    with open(checksums_file, 'w') as f:
        if os.path.exists(template_path):
            f.write(f"template={get_sha256(template_path)}\n")
        f.write(f"script={get_sha256(script_path)}\n")
        f.write(f"env={env_hash}\n")
        f.write(f"containerfile={get_sha256(containerfile_path)}\n")
        # Re-write any preserved preference entries
        for key in ["pref_continue", "pref_continue_hash"]:
            if key in existing:
                f.write(f"{key}={existing[key]}\n")


def read_checksums(checksums_file):
    result = {}
    if not os.path.exists(checksums_file):
        return result
    with open(checksums_file, 'r') as f:
        for line in f:
            line = line.strip()
            if '=' in line:
                key, value = line.split('=', 1)
                result[key] = value
    return result


def save_drift_pref(checksums_file, state_hash):
    """Save a remembered drift-continue choice (always 'yes') keyed by state hash."""
    os.makedirs(os.path.dirname(checksums_file), exist_ok=True)
    prefs = read_checksums(checksums_file)
    prefs["pref_continue"] = "yes"
    prefs["pref_continue_hash"] = state_hash
    with open(checksums_file, 'w') as f:
        f.writelines(f"{key}={value}\n" for key, value in prefs.items())


def get_drift_pref(checksums_file, state_hash):
    """Return remembered drift choice if the state hash matches, else None."""
    prefs = read_checksums(checksums_file)
    if prefs.get("pref_continue_hash") == state_hash:
        return prefs.get("pref_continue")
    return None


class EnterPod:
    def __init__(self):
        self.real_home_dir = os.path.expanduser("~")
        self.username = os.getlogin() if sys.platform != "win32" else "dev"
        self.script_path = os.path.abspath(__file__)
        self.project_dir = os.getcwd()
        self.project_name = ""
        self.image_name = ""
        self.container_name = ""
        self.containerfile_path = ""
        self.checksums_file = ""
        self.container_home = ""
        self.template_dir = None
        self.available_templates = []
        self.template_name = "default"
        self.template_explicitly_set = False
        self.template_path = ""
        self.cf_info = None

        self.args = self.parse_args()

    def list_templates(self):
        try:
            template_dir = importlib.resources.files("enterpod") / "containerfiles"
            if template_dir.is_dir():
                return template_dir, [
                    item.name for item in template_dir.iterdir()
                    if item.is_file() and not item.name.startswith(".")
                ]
        except Exception as e:
            print(f"Error loading internal template registry: {e}")
            sys.exit(1)
        return None, []

    def parse_args(self):
        template_dir, available_templates = self.list_templates()
        self.template_dir = template_dir
        self.available_templates = available_templates
        template_help_str = f"Specific template filename to use (Available: {', '.join(available_templates)})"

        parser = argparse.ArgumentParser(description="Dev container launcher")
        parser.add_argument("--version", action="version", version=f"enterpod {get_enterpod_version()}")
        parser.add_argument("--init", action="store_true", help="Generate Containerfile.dev only. Do not build or enter container.")
        parser.add_argument("--copy", action="store_true", help="Copy host configs into .container-home")
        parser.add_argument("--force", action="store_true", help="Remove and recreate container")
        parser.add_argument("--rebuild", action="store_true", help="Rebuild image from existing Containerfile.dev")
        parser.add_argument("--update", action="store_true", help="Overwrite local Containerfile.dev with latest template")
        parser.add_argument("--verbose", action="store_true", help="Show full build/create logging output")
        parser.add_argument("--template", default=None, help=template_help_str)
        parser.add_argument("--project-dir", help="Initialize environment inside specific target path")
        parser.add_argument("-e", "--env", action="append", default=[], help="Pass custom environment variables (e.g., -e KEY=VAL)")
        parser.add_argument("--ro-mount", action="append", default=[], help="Pass custom read only mounts (e.g., --ro-mount /vol)")
        parser.add_argument("-c", "--cmd", type=str, help="Override the container's CMD (e.g., --cmd \"bash -c 'echo hi'\")")
        parser.add_argument("--copy-dir", action="append", default=[], 
                            help="Additional host directory to copy from user into container home (repeatable, e.g., --copy-dir .npmrc)")
        parser.add_argument("--podman-socket", action="store_true", help="Expose the host Podman API inside the container")
        args = parser.parse_args()

        self.cmd_override = None
        if args.cmd:
            try:
                self.cmd_override = shlex.split(args.cmd)
            except ValueError as e:
                print(f"Error: could not parse --cmd value {args.cmd!r}: {e}")
                sys.exit(1)
            if not self.cmd_override:
                print("Error: --cmd resolved to an empty command.")
                sys.exit(1)

        # Force rebuild after update
        if args.update:
            args.rebuild = True
        return args

    def _maybe_backup_template(self):
        if not (self.args.update and os.path.exists(self.template_path)):
            return
        print(f"Updating local Containerfile.dev from master template '{self.template_name}'...")
        if os.path.exists(self.containerfile_path):
            print("⚠️ old Containerfile.dev file moved to Containerfile.dev.old")
            shutil.move(self.containerfile_path, f"{self.containerfile_path}.old")

    def setup_paths(self):
        if self.args.project_dir:
            os.makedirs(self.args.project_dir, exist_ok=True)
            self.project_dir = os.path.abspath(self.args.project_dir)
        else:
            self.project_dir = os.getcwd()

        self.containerfile_path = os.path.join(self.project_dir, "Containerfile.dev")
        self.checksums_file = os.path.join(self.project_dir, ".container-home", ".checksums")
        self.container_home = os.path.join(self.project_dir, ".container-home")

        # Context shift
        os.chdir(self.project_dir)
        self.project_name = os.path.basename(self.project_dir)
        slug = re.sub(r"[^a-z0-9]+", "-", self.project_name.lower()).strip("-") or "project"
        real = os.path.realpath(self.project_dir)
        digest = hashlib.sha256(real.encode()).hexdigest()[:8]
        self.image_name = f"{slug}-dev-{digest}"
        self.container_name = f"{slug}-{digest}"

        # Load Containerfile info
        self.cf_info = ContainerfileInfo.load(self.containerfile_path)

    def resolve_template(self):
        self.template_explicitly_set = self.args.template is not None
        self.template_name = self.args.template if self.args.template else "default"

        # Auto-detect template from existing Containerfile
        if self.cf_info.template_source and not self.template_explicitly_set:
            self.template_name = self.cf_info.template_source

        if self.template_name not in self.available_templates:
            print(f"Error: template '{self.template_name}' not found.")
            print(f"Available templates: {', '.join(self.available_templates)}")
            sys.exit(1)

        try:
            self.template_path = os.path.abspath(str(self.template_dir / self.template_name))
        except Exception as e:
            print(f"Error resolving package template paths: {e}")
            sys.exit(1)

        # Mismatch check
        if self.template_explicitly_set and self.cf_info.template_source and self.template_name != self.cf_info.template_source:
            print("⚠️  WARNING: Mismatch detected!")
            print(f"  - Requested template via flag: '{self.template_name}'")
            print(f"  - Existing Containerfile.dev template: '{self.cf_info.template_source}'")
            print()
            response = input("Do you want to overwrite Containerfile.dev with the fresh template and force an update? (y/N): ")
            if response.strip().lower() in ['y', 'yes']:
                self.args.update = True
                self.args.rebuild = True
            else:
                print("Aborting execution.")
                sys.exit(0)
        
    def check_freshness(self):
        """Detect drift and prompt user to continue."""
        if not (os.path.exists(self.checksums_file) and os.path.exists(self.containerfile_path) and os.path.exists(self.template_path)):
            return

        template_outdated = False
        script_changed = False
        env_changed = False
        containerfile_changed = False

        # Check if master template is newer than when Containerfile.dev was generated
        if self.cf_info.generated_on:
            gen_epoch = self.cf_info.generated_on.timestamp()
            master_epoch = os.path.getmtime(self.template_path)
            if master_epoch > gen_epoch:
                template_outdated = True

        # Parse checksums and detect changes
        saved = read_checksums(self.checksums_file)

        # Check script changes
        current_script_hash = get_sha256(self.script_path)
        script_changed = saved.get("script") and current_script_hash != saved["script"]

        # Check -e flag changes
        current_env_hash = hashlib.sha256(";".join(sorted(self.args.env)).encode()).hexdigest()
        env_changed = saved.get("env") and current_env_hash != saved["env"]

        # Check local Containerfile.dev changes
        current_containerfile_hash = get_sha256(self.containerfile_path)
        containerfile_changed = saved.get("containerfile") and current_containerfile_hash != saved["containerfile"]

        if not (template_outdated or script_changed or env_changed or containerfile_changed):
            return

        print("\n=== Changes detected since container was created ===")
        need_ask = False
        drift_parts = []
        if template_outdated:
            drift_parts.append(f"template:{get_sha256(self.template_path)}")
            print(f"  The master template ({self.template_name}) has updates.")
            if not self.args.update:
                print("  -> Run: enterpod --update (to pull the fresh template and rebuild)")
        if script_changed:
            drift_parts.append(f"script:{current_script_hash}")
            print("  enterpod script logic has changed")
            if not self.args.force and not self.args.rebuild:
                need_ask = True
                print("  -> run: enterpod --force --rebuild (to remove and rebuild the container)")
        if env_changed:
            drift_parts.append(f"env:{current_env_hash}")
            print("  Environment variables (-e flags) have changed")
            if not self.args.force:
                need_ask = True
                print("  -> run: enterpod --force (to remove and recreate the container)")
        if containerfile_changed:
            drift_parts.append(f"containerfile:{current_containerfile_hash}")
            print("  Local Containerfile.dev has changed")
            if not self.args.rebuild:
                need_ask = True
                print("  -> Run: enterpod --rebuild  (to rebuild the container)")
        print("===================================================\n")

        if not need_ask:
            return

        # Compute a hash of the current change state for preference matching
        state_hash = hashlib.sha256("|".join(sorted(drift_parts)).encode()).hexdigest()
        remembered = get_drift_pref(self.checksums_file, state_hash)
        if remembered is not None:
            print("Using remembered choice to continue anyway")
            response = remembered
        else:
            response = input("Would you like to continue anyway? (y/N/r=remember yes): ")
            if response.strip().lower() == 'r':
                save_drift_pref(self.checksums_file, state_hash)
                response = "yes"

        if response.strip().lower() not in ['y', 'yes']:
            sys.exit(0)

    def initialize_containerfile(self):
        """Generate Containerfile.dev from template if missing."""
        if os.path.exists(self.containerfile_path):
            if self.args.init:
                print(f"{self.containerfile_path} already exists.")
                sys.exit(0)
            return

        if not self.args.project_dir and not self.args.update and not self.args.init:
            print(f"No Containerfile.dev found in {os.getcwd()}")
            response = input(f"Would you like to initialize Containerfile.dev here using template '{self.template_name}'? (y/N): ")
            if response.strip().lower() not in ['y', 'yes']:
                print("Initialization aborted.")
                sys.exit(0)

        if not os.path.exists(self.template_path):
            print(f"Error: Template file not found at {self.template_path}")
            sys.exit(1)

        print(f"Generating Containerfile.dev from template '{self.template_name}'...")
        now_str = datetime.datetime.now().astimezone().strftime("%a, %d %b %Y %H:%M:%S %z")
        with open(self.containerfile_path, 'w') as out_f:
            out_f.write("# Generated by enterpod: https://github.com/LeroyR/EnterPod\n")
            out_f.write(f"# Template Source: {self.template_name}\n")
            out_f.write(f"# Generated on: {now_str}\n\n")
            with open(self.template_path, 'r') as in_f:
                out_f.write(in_f.read())

        # Reload now that the file exists
        self.cf_info = ContainerfileInfo.load(self.containerfile_path)
        print(f"Installed {self.containerfile_path}")
        print("\n⚠️  Read Containerfile.dev for additional setup steps  ⚠️\n")

        self._ensure_gitignore()

        if self.args.init:
            sys.exit(0)

    def build_image(self):
        """Build podman image, return True if image changed."""
        image_changed = False
        image_exists = subprocess.run(["podman", "image", "exists", self.image_name]).returncode == 0

        if not image_exists or self.args.rebuild:
            old_id = subprocess.run(
                ["podman", "images", "-q", self.image_name], capture_output=True, text=True
            ).stdout.strip().split('\n')[0]

            uid = os.getuid()
            gid = os.getgid()

            build_cmd = [
                "podman", "build",
                "--build-arg", f"USER_ID={uid}",
                "--build-arg", f"GROUP_ID={gid}",
                "--build-arg", f"USER_NAME={self.username}",
                "-t", self.image_name,
                "-f", self.containerfile_path,
                self.project_dir
            ]
            if self.args.verbose:
                build_cmd.insert(1, "--log-level=debug")
            run_with_spinner(
                f"Building image '{self.image_name}'",
                build_cmd,
                self.args.verbose
            )

            new_id = subprocess.run(
                ["podman", "images", "-q", self.image_name], capture_output=True, text=True
            ).stdout.strip().split('\n')[0]
            if old_id != new_id:
                image_changed = True

            # Update checksums after rebuild
            write_checksums(
                self.checksums_file,
                self.template_path,
                self.script_path,
                self.args.env,
                self.containerfile_path
            )

        return image_changed

    def _prompt_copy(self, existing_dirs, home_exists):
        print("Copy these host config dirs to container home?")
        for d in existing_dirs:
            print(f"  ~/{d}")
        if home_exists:
            print("!!! This will overwrite current .container-home !!!")
        return input("(y/n): ").strip().lower().startswith('y')

    def _ensure_gitignore(self):
        """Add .container-home to the project's .gitignore if not already present."""
        gitignore_path = os.path.join(self.project_dir, ".gitignore")
        entry_name = ".container-home"

        def _normalize(line: str) -> str:
            # Tolerate leading/trailing slashes and whitespace: "/.container-home/",
            # ".container-home/", ".container-home", etc. all match.
            return line.strip().lstrip("/").rstrip("/")

        existing_lines = []
        if os.path.exists(gitignore_path):
            with open(gitignore_path, "r") as f:
                existing_lines = f.readlines()

        if any(_normalize(line) == entry_name for line in existing_lines):
            return  # already ignored

        try:
            needs_separator = bool(existing_lines) and existing_lines[-1].strip() != ""
            with open(gitignore_path, "a") as f:
                if existing_lines and not existing_lines[-1].endswith("\n"):
                    f.write("\n")
                if needs_separator:
                    f.write("\n")
                f.write("# enterpod container home (added automatically)\n")
                f.write(f"{entry_name}/\n")
        except OSError as e:
            print(f"⚠️  Could not update {gitignore_path}: {e}")
            return

        if existing_lines:
            print(f"Added '{entry_name}/' to {gitignore_path}")
        else:
            print(f"Created {gitignore_path} with '{entry_name}/'")

    def start_container(self):
        """Start an existing (stopped) container."""
        if get_container_running(self.container_name):
            print(f"Container '{self.container_name}' is running, attaching...")
        else:
            print(f"Container '{self.container_name}' exists but stopped, starting...")
            subprocess.run(["podman", "start", self.container_name], check=True)

    def copy_home(self, is_new_container):
        """Copy host config files into .container-home (with prompting)."""
        user_maybe_copy = list(self.args.copy_dir) + self.cf_info.copy_dirs

        existing_dirs = []
        for d in user_maybe_copy:
            try:
                target_path = (Path(self.real_home_dir) / d).resolve()
                if target_path.is_relative_to(self.real_home_dir) and target_path.exists():
                    existing_dirs.append(d)  # or append target_path / str(target_path)
            except (ValueError, RuntimeError) as e:
                continue

        missing_dirs = [
            d for d in user_maybe_copy
            if not os.path.exists(os.path.join(self.real_home_dir, d))
        ]
        if missing_dirs:
            print("⚠️  The Template wants to copy the following MISSING dirs")
            for d in missing_dirs:
                print(f"  ~/{d}")

        if not existing_dirs:
            if self.args.copy:
                print("No host config dirs found to copy.")
            return

        home_exists = os.path.exists(self.container_home)

        if is_new_container:
            # On creation: prompt if we can't infer intent from --copy vs home state
            if self.args.copy == home_exists:
                should_copy = self._prompt_copy(existing_dirs, home_exists)
            else:
                should_copy = self.args.copy
        else:
            # On attach: only copy if --copy was explicitly requested
            if not self.args.copy:
                return
            should_copy = self._prompt_copy(existing_dirs, home_exists=True)

        if should_copy:
            copy_dirs(self.container_home, self.real_home_dir, existing_dirs)
            print(f"copied host config dirs to {self.container_home}")

    def create_container(self):
        """Create and start a brand-new container. No copy, no exec."""
        print(f"Creating container environment: {self.container_name}")
        os.makedirs(os.path.join(self.container_home, "bash"), exist_ok=True)

        socket_args = []
        if self.args.podman_socket:
            # Ensure podman socket is up (needed by the DOCKER_HOST env we inject)
            runtime_dir = os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
            podman_sock = os.path.join(runtime_dir, "podman/podman.sock")
            if not os.path.exists(podman_sock):
                print("Starting podman socket...")
                try:
                    subprocess.run(["systemctl", "--user", "start", "podman.socket"], check=True)
                except (FileNotFoundError, subprocess.CalledProcessError) as e:
                    print(f"Error: could not start podman.socket ({e}).")
                    sys.exit(1)
            socket_args = [
                "-v", f"{podman_sock}:{podman_sock}",
                "-e", f"DOCKER_HOST=unix://{podman_sock}",
            ]

        optional_mounts = []
        if os.path.exists(os.path.join(self.real_home_dir, ".tmux.conf")):
            optional_mounts.extend([
                "-v", f"{self.real_home_dir}/.tmux.conf:/home/{self.username}/.tmux.conf:ro"
            ])

        for vol in list(self.args.ro_mount) + self.cf_info.volumes:
            optional_mounts.extend(["-v", f"{vol}:{vol}:ro"])

        write_checksums(
            self.checksums_file,
            self.template_path,
            self.script_path,
            self.args.env,
            self.containerfile_path,
        )

        create_cmd = [
            "podman", "create",
            "--name", self.container_name,
            "--hostname", self.container_name,
            "--userns=keep-id",
            "--network=host",
            "--security-opt", "label=disable",
            "--security-opt", "no-new-privileges",
            "--cap-drop=all",
            "--read-only",
            "--tmpfs", "/tmp", "--tmpfs", "/var/tmp",
            "-v", f"{self.project_dir}/.container-home:/home/{self.username}",
            "-v", f"{self.project_dir}:/home/{self.username}/{self.project_name}",
            "-v", f"/home/{self.username}/{self.project_name}/.container-home", # hide .container-home inside the container (already mounted in ~)
            "-v", f"{self.project_dir}/.container-home/bash:/home/{self.username}/.bash_history_dir",
            "-e", f"HISTFILE=/home/{self.username}/.bash_history_dir/.bash_history",
        ]
        create_cmd.extend(socket_args)

        for env_var in self.args.env:
            create_cmd.extend(["-e", env_var])

        create_cmd.extend(optional_mounts)
        create_cmd.extend([
            "-w", f"/home/{self.username}/{self.project_name}",
            self.image_name, "sleep", "infinity",
        ])

        run_with_spinner(
            "Creating container (first run may take 30-60s for UID remapping)",
            create_cmd,
            self.args.verbose,
        )
        subprocess.run(["podman", "start", self.container_name], capture_output=True, check=True)

    def exec_into(self, cmd_override=None):
        """Replace this process with an interactive shell inside the container."""
        exec_into_container(
            self.container_name, self.project_name, self.cf_info, cmd_override
        )

    def run(self):
        check_podman_installed()
        self.setup_paths()
        self.resolve_template()

        self._maybe_backup_template()
        self.check_freshness()
        self.initialize_containerfile()

        image_changed = self.build_image()
        container_exists = subprocess.run(["podman", "container", "exists", self.container_name]).returncode == 0

        # If layers changed (or --force), tear down the stale container
        if (self.args.force or image_changed) and container_exists:
            print("Tearing down old container environment (layers modified or force applied)...")
            subprocess.run(["podman", "rm", "-v", "-t", "3", "-f", self.container_name], capture_output=True)
            container_exists = False

        # Populate ~ in the container
        self.copy_home(is_new_container=not container_exists)

        if container_exists:
            self.start_container()
        else:
            self.create_container()

        # hand the terminal over to the container
        self.exec_into(self.cmd_override)


def main():
    EnterPod().run()

if __name__ == "__main__":
    main()
