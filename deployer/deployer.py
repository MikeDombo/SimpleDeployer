from fnmatch import fnmatch
import hashlib
import json
import os
import shutil
import tempfile
from pathlib import Path
from typing import Callable, Dict, Iterable, Set
import git
import subprocess
import sys

import click
import yaml

home = Path.home()
config_path = Path.joinpath(home, ".deployer")
config_file = Path.joinpath(config_path, "deployer.yaml")
# Records which files each definition has deployed, so files that are later removed
# from the repository can be removed from the output directory too.
state_path = Path.joinpath(config_path, "state")


@click.command()
@click.option("--create/--no-create", default=True,
              help="Should automatically create config file if it doesn't already exist. "
                   "Default is to automatically create.")
@click.option("-f", "--file", default=config_file, type=click.Path(exists=False, file_okay=True, dir_okay=False,
                                                                   readable=True, resolve_path=True),
              help="Config file to use or create")
@click.option("--prompt", default=False, is_flag=True, help="Ask before running on each configured repository")
@click.option("-v", "--verbose", default=False, is_flag=True)
def main(create, file, prompt, verbose):
    if type(file) is str:
        file = Path(file)
    if Path.exists(file):
        with open(str(file), 'r') as cfg:
            run(yaml.safe_load(cfg), prompt, verbose)
    elif create:
        try:
            file.parent.mkdir(parents=True, exist_ok=True)
            cfg = open(str(file), 'w')
        except OSError as e:
            raise click.FileError(str(file), hint=f"unable to create example config file: {e}")
        with cfg:
            print(f"Creating example config file at {file}")
            yaml.safe_dump({"definitions": [
                {"repository": "https://github.com...",
                 "sourceDir": ".",
                 "outDir": "c:\\Users\\mikep\\Desktop\\test",
                 "ignore": [".*/*"],
                 "noOverwrite": []
                 }
            ]}, cfg)


def run(config: Dict, prompt: bool, verbose=False):
    for definition in config["definitions"]:
        out_dir = Path(definition["outDir"]).absolute()
        if prompt:
            if not query_yes_no(f"Run for {definition['repository']} to write into {out_dir}?"):
                continue
        try:
            # Get temp dir
            temp_dir = Path(tempfile.mkdtemp())

            # Clone requested repo with no history
            print(f"Cloning repo {definition['repository']}" +
                  (f" branch: {definition['branch']}" if "branch" in definition else "") +
                  (f" to {temp_dir}" if verbose else ""))
            if "branch" in definition:
                git.Repo.clone_from(definition["repository"], temp_dir, depth=1, branch=definition["branch"])
            else:
                git.Repo.clone_from(definition["repository"], temp_dir, depth=1)

            src_dir = temp_dir.joinpath(Path(definition.get("sourceDir", ".")))
            ignore_patterns = definition.get("ignore", [])
            no_overwrite_patterns = definition.get("noOverwrite", [])

            # All matchers take paths relative to the source/output root, using "/" separators
            def ignorer(rel_path, is_dir=False):
                if is_dir and rel_path and rel_path[-1] != "/":
                    rel_path += "/"
                return matches_any(rel_path, ignore_patterns)

            def non_overwriter(rel_path):
                return matches_any(rel_path, no_overwrite_patterns)

            manifest_path = get_manifest_path(definition, out_dir)
            previously_deployed = load_manifest(manifest_path)
            source_files = list_source_files(str(src_dir), ignore=ignorer)

            # Files we deployed last time which are no longer in the repository
            stale = previously_deployed - source_files
            if definition.get("deleteRemoved", True):
                not_deleted = delete_removed(out_dir, stale, ignore=ignorer, no_overwrite=non_overwriter,
                                             verbose=verbose)
            else:
                not_deleted = stale

            copied = cp(str(src_dir), str(out_dir), ignore=ignorer, no_overwrite=non_overwriter, verbose=verbose)

            # Keep tracking anything still deployed by us: freshly copied files, files we deployed before which
            # were not overwritten this time, and removed files we did not (or could not) delete.
            save_manifest(manifest_path, definition, out_dir,
                          copied | (previously_deployed & source_files) | not_deleted)
        finally:
            try:
                if verbose:
                    print(f"Cleaning up temporary directory {str(temp_dir)}")
                shutil.rmtree(str(temp_dir))
            except PermissionError:
                if verbose:
                    print(f"Failed to delete temporary directory {str(temp_dir)}")

        print("Running post install scripts if any")
        for command in definition.get("postInstall", []):
            print(command)
            subprocess.Popen(command, cwd=str(out_dir), stdout=sys.stdout, stderr=sys.stderr, shell=True).wait()
        print("=" * 30)
        print()


def matches_any(rel_path: str, patterns: Iterable[str]) -> bool:
    return any(fnmatch(rel_path, pat) for pat in patterns)


def walk_relative(src: str):
    """Like os.walk, but yields the directory relative to src as a "/" separated path ("" for src itself)"""
    for src_dir, dirs, files in os.walk(src):
        rel_dir = os.path.relpath(src_dir, src)
        rel_dir = "" if rel_dir == "." else Path(rel_dir).as_posix()
        yield src_dir, rel_dir, files


def join_rel(rel_dir: str, name: str) -> str:
    return f"{rel_dir}/{name}" if rel_dir else name


def list_source_files(src: str, ignore: Callable) -> Set[str]:
    """Relative paths of every file in src which is not ignored, i.e. every file that will be deployed"""
    return {join_rel(rel_dir, file)
            for _, rel_dir, files in walk_relative(src)
            for file in files
            if not ignore(join_rel(rel_dir, file))}


def get_manifest_path(definition: Dict, out_dir: Path) -> Path:
    key = "\n".join([str(out_dir), definition["repository"], str(definition.get("sourceDir", "."))])
    return state_path.joinpath(hashlib.sha256(key.encode("utf-8")).hexdigest() + ".json")


def load_manifest(manifest_path: Path) -> Set[str]:
    try:
        with open(str(manifest_path), "r") as f:
            return set(json.load(f).get("files", []))
    except FileNotFoundError:
        return set()
    except (OSError, ValueError, AttributeError) as e:
        print(f"Unable to read deployment record {manifest_path}, removed files will not be deleted this time: {e}")
        return set()


def save_manifest(manifest_path: Path, definition: Dict, out_dir: Path, files: Set[str]):
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = manifest_path.with_suffix(".tmp")
    with open(str(tmp_path), "w") as f:
        json.dump({"repository": definition["repository"],
                   "sourceDir": str(definition.get("sourceDir", ".")),
                   "outDir": str(out_dir),
                   "files": sorted(files)}, f, indent=2)
    os.replace(str(tmp_path), str(manifest_path))


def is_within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def delete_removed(out_dir: Path, stale: Iterable[str], ignore: Callable, no_overwrite: Callable,
                   verbose: bool) -> Set[str]:
    """
    Delete files which were previously deployed into out_dir but no longer exist in the source.
    Files matching an ignore or noOverwrite pattern are left alone. Directories left empty are removed.
    Returns the files which should have been deleted but could not be, so that they stay tracked.
    """
    not_deleted = set()
    root = out_dir.resolve()
    for rel_path in sorted(stale):
        if ignore(rel_path) or no_overwrite(rel_path):
            if verbose:
                print(f"Not deleting removed file because it is ignored or not allowed to be overwritten {rel_path}")
            continue

        parts = rel_path.split("/")
        target = out_dir.joinpath(*parts)
        # Never follow ".." or a symlinked parent directory out of the output directory
        if ".." in parts or Path(rel_path).is_absolute() or not is_within(target.parent.resolve(), root):
            print(f"Not deleting {target} because it is outside of {out_dir}")
            continue

        if target.is_symlink() or target.is_file():
            print(f"Deleting removed file {target}")
            try:
                target.unlink()
            except OSError as e:
                print(e)
                not_deleted.add(rel_path)
                continue
        elif target.exists():
            print(f"Not deleting {target} because it is now a directory")
            continue

        # Clean up directories which are now empty, up to (but not including) out_dir itself
        parent = target.parent
        while parent != out_dir and is_within(parent, out_dir):
            try:
                parent.rmdir()
            except OSError:
                break  # Not empty, or not removable
            if verbose:
                print(f"Deleted empty directory {parent}")
            parent = parent.parent
    return not_deleted


def cp(src, dest, ignore, no_overwrite, verbose) -> Set[str]:
    """Copy src into dest, returning the relative paths of the files which were copied"""
    copied = set()
    for src_dir, rel_dir, files in walk_relative(src):
        dst_dir = os.path.join(dest, rel_dir) if rel_dir else dest
        if not os.path.exists(dst_dir) and not ignore(rel_dir, True):
            Path(dst_dir).mkdir(parents=True, exist_ok=True)
        for file in files:
            rel_file = join_rel(rel_dir, file)
            src_file = os.path.join(src_dir, file)
            dst_file = os.path.join(dst_dir, file)
            if not ignore(rel_file):
                allowed_to_overwrite = not no_overwrite(rel_file)
                if not os.path.exists(dst_file) or allowed_to_overwrite:
                    try:
                        shutil.copy2(src_file, dst_dir)
                        copied.add(rel_file)
                    except PermissionError as e:
                        print(e)
                elif not allowed_to_overwrite and verbose:
                    print(f"Skipping because file exists and not allowed to overwrite {dst_file}")
            elif verbose:
                print(f"Ignoring {src_file}")
    return copied


def query_yes_no(question, default="yes"):
    valid = {"yes": True, "y": True, "ye": True,
             "no": False, "n": False}
    if default is None:
        prompt = " [y/n] "
    elif default == "yes":
        prompt = " [Y/n] "
    elif default == "no":
        prompt = " [y/N] "
    else:
        raise ValueError("invalid default answer: '%s'" % default)

    while True:
        sys.stdout.write(question + prompt)
        choice = input().lower()
        if default is not None and choice == '':
            return valid[default]
        elif choice in valid:
            return valid[choice]
        else:
            sys.stdout.write("Please respond with 'yes' or 'no' "
                             "(or 'y' or 'n').\n")


if __name__ == "__main__":
    main()
