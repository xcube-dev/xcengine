# Copyright (c) 2024-2026 by Brockmann Consult GmbH
# Permissions are hereby granted under the terms of the MIT License:
# https://opensource.org/licenses/MIT.

import io
import json
import os
import shutil
import signal
import sys
import tarfile
import subprocess
import logging
import pathlib
import shutil
import textwrap
import time
import uuid
import datetime
from collections.abc import Mapping, Generator, Iterable
from typing import Any, ClassVar

import docker
from docker.errors import BuildError
from docker.models.containers import Container
from docker.models.images import Image
import fsspec
import nbconvert
import nbformat
import yaml

import xcengine
from xcengine import util
from xcengine.parameters import NotebookParameters

LOGGER = logging.getLogger(__name__)
logging.basicConfig(level=logging.INFO)


class ScriptCreator:
    """Turn a Jupyter notebook into a set of scripts"""

    nb_path: pathlib.Path | str
    notebook: nbformat.NotebookNode
    nb_params: NotebookParameters = NotebookParameters({})

    def __init__(self, nb_path: pathlib.Path | str):
        """
        Instantiate a ScriptCreator for a specified notebook

        :param nb_path: filesystem path or fsspec-parseable specifier
          (e.g. HTTP URL) to the input notebook
        """
        self.nb_path = nb_path
        with fsspec.open(str(nb_path)) as fh:
            self.notebook = nbformat.read(fh, as_version=4)
        self.process_params_cell()

    def convert_notebook_to_script(
        self, output_dir: pathlib.Path, clear_output=False
    ) -> None:
        output_dir.mkdir(parents=True, exist_ok=True)
        if clear_output:
            util.clear_directory(output_dir)
        exporter = nbconvert.PythonExporter()
        body, resources = exporter.from_notebook_node(self.notebook)
        with open(output_dir / "user_code.py", "w") as fh:
            fh.write(
                "import unittest.mock\n"
                "get_ipython = unittest.mock.MagicMock\n"
            )
            fh.write(body)
        parent_dir = pathlib.Path(__file__).parent
        shutil.copy2(parent_dir / "wrapper.py", output_dir / "execute.py")
        for filename in "parameters.py", "util.py":
            shutil.copy2(parent_dir / filename, output_dir / filename)
        with open(output_dir / "parameters.yaml", "w") as fh:
            fh.write(self.nb_params.to_yaml())

    def process_params_cell(self) -> None:
        params_cell_index = None
        for i, cell in enumerate(self.notebook.cells):
            if (
                hasattr(md := cell.metadata, "tags")
                and "parameters" in md.tags
            ):
                params_cell_index = i
                break
        if params_cell_index is not None:
            # Collect the code from the cells preceding the parameter cell
            # (because it might be a necessary preliminary to executing the
            # parameter cell itself).
            setup_node = nbformat.from_dict(self.notebook)
            setup_node.cells = setup_node.cells[:params_cell_index]
            exporter = nbconvert.PythonExporter()
            setup_code, _ = exporter.from_notebook_node(setup_node)
            # Mock out the get_ipython function in case there are any IPython
            # magic commands in the notebook. This effectively turns them into
            # no-ops.
            setup_code = (
                "import unittest.mock\n"
                "get_ipython = unittest.mock.MagicMock\n" + setup_code
            )
            params_node = nbformat.from_dict(self.notebook)
            params_node.cells = [params_node.cells[params_cell_index]]
            params_code, _ = exporter.from_notebook_node(params_node)
            cwd = pathlib.Path(self.nb_path).parent
            # nb_path might be a URL, so cwd is not guaranteed to be a valid
            # directory. We check for this below.
            self.nb_params = NotebookParameters.from_code(
                params_code,
                setup_code=setup_code,
                cwd=cwd if cwd.is_dir() else None,
            )
            self.notebook.cells.insert(
                params_cell_index + 1,
                {
                    "cell_type": "code",
                    "execution_count": 0,
                    "id": str(uuid.uuid4()),
                    "metadata": {},
                    "outputs": [],
                    "source": "__xce_set_params()",
                },
            )

    def create_cwl(self, image_tag: str) -> dict[str, Any]:
        script_id = "xce_script"
        output_id = "results"
        return {
            "cwlVersion": "v1.0",
            "$namespaces": {"s": "https://schema.org/"},
            "s:version": "1.0.0",
            "s:softwareVersion": "1.0.0",
            "schemas": [
                "http://schema.org/version/9.0/schemaorg-current-http.rdf"
            ],
            "$graph": [
                {
                    "class": "Workflow",
                    "id": self.nb_params.config.get(
                        "workflow_id", self.nb_path.stem
                    ),
                    "label": "xcengine notebook",
                    "doc": "xcengine notebook",
                    "requirements": [],
                    "inputs": self.nb_params.get_cwl_workflow_inputs(),
                    "outputs": [
                        {
                            "id": "stac_catalog",
                            "type": "Directory",
                            "outputSource": [f"run_script/{output_id}"],
                        }
                    ],
                    "steps": {
                        "run_script": {
                            "run": f"#{script_id}",
                            "in": self.nb_params.get_cwl_step_inputs(),
                            "out": [output_id],
                        }
                    },
                },
                {
                    "class": "CommandLineTool",
                    "id": script_id,
                    "requirements": {
                        "DockerRequirement": {"dockerPull": image_tag}
                    },
                    "hints": {"DockerRequirement": {"dockerPull": image_tag}},
                    "baseCommand": [
                        "/usr/local/bin/_entrypoint.sh",
                        "python",
                        "/home/mambauser/execute.py",
                    ],
                    "arguments": ["--batch", "--eoap"],
                    # TODO: Handle stage-in and stage-out properly
                    "inputs": self.nb_params.get_cwl_commandline_inputs(),
                    "outputs": {
                        output_id: {
                            "type": "Directory",
                            "outputBinding": {"glob": "."},
                        }
                    },
                },
            ],
        }


class ImageBuilder:
    """Builds docker images from notebooks and runs containers from them

    This class creates a docker image from a Jupyter notebook and optionally
    runs a container initialized from that image.
    """

    tag_format: ClassVar[str] = "%Y.%m.%d.%H.%M.%S"
    default_base_image: ClassVar[str] = "mambaorg/micromamba:2.9.0-ubuntu24.04"

    notebook: pathlib.Path | str
    environment: pathlib.Path | str | None
    include_directory: bool
    build_includes: list[pathlib.Path | str]
    base_image: str
    tag: str

    def __init__(
        self,
        notebook: pathlib.Path | str,
        environment: pathlib.Path | str | None,
        build_dir: pathlib.Path,
        tag: str | None,
        base_image: str | None = None,
    ):
        self.notebook = notebook
        self.build_dir = build_dir
        self.script_creator = ScriptCreator(self.notebook)
        nb_config = self.script_creator.nb_params.config
        self.base_image = base_image or nb_config.get(
            "base_image", self.default_base_image
        )
        if tag is None:
            LOGGER.info("No tag specified; looking for one in the notebook.")
            nb_tag = nb_config.get("container_image_tag", None)
            if nb_tag is not None:
                LOGGER.info(f"Using tag {nb_tag} from notebook.")
                self.tag = str(nb_tag)
            else:
                timestamp = datetime.datetime.now(datetime.UTC).strftime(
                    self.tag_format
                )
                self.tag = f"{notebook.stem}:{timestamp}"
                LOGGER.info(f"No tag in notebook; using {self.tag}")
        else:
            self.tag = tag

        self.include_directory = nb_config.get("include_directory", False)
        self.build_includes = nb_config.get("build_includes", [])
        LOGGER.info(f"Build includes: {self.build_includes}")

        if environment is not None:
            self.environment = environment
        else:
            LOGGER.info(
                "Looking for environment file configuration in the notebook."
            )
            nb_env = nb_config.get("environment_file", None)
            if nb_env is not None:
                LOGGER.info(
                    f"Using environment file {nb_env} as specified in notebook."
                )
                self.environment = notebook.parent / nb_env
            else:
                LOGGER.info(f"No environment specified in notebook.")
                LOGGER.info(f'Looking for a file named "environment.yml".')
                notebook_sibling = notebook.parent / "environment.yml"
                if notebook_sibling.is_file():
                    self.environment = notebook_sibling
                    LOGGER.info(f"Using environment from {notebook_sibling}")
                else:
                    LOGGER.info(f"No environment found at {notebook_sibling}")
                    self.environment = None

    def build(
        self,
        skip_build: bool = False,
        with_eoap: bool = True,
        with_xcube: bool = True,
    ) -> Image | None:
        self.script_creator.convert_notebook_to_script(self.build_dir)
        LOGGER.info("Notebook converted")
        if self.environment:
            with fsspec.open(str(self.environment), "r") as fh:
                env_def = yaml.safe_load(fh)
        else:
            LOGGER.warning(
                f"No environment file found; "
                f"trying to reproduce current environment in Docker image. "
                f"This is not guaranteed to work reliably!"
            )
            env_def = self.export_conda_env()

        LOGGER.info("Adding any additional required packages to environment.")
        extra_packages = ["pyyaml"]  # always needed for parameter data files
        if with_eoap:
            extra_packages.append("pystac")  # for stage-in / stage-out
            if any(
                isinstance(d, str) and d.startswith("xarray")
                for d in env_def["dependencies"]
            ):
                # The test above will catch "xarray" followed by a version
                # specification. It will also catch packages like
                # xarray-spatial and xarrayutils which have "xarray" as a
                # prefix. This is a feature, not a bug, because any such
                # package almost certainly has xarray as a dependency.
                extra_packages += ["zarr", "netcdf4"]  # for Dataset export
        if with_xcube:
            extra_packages.append("xcube")  # for xcube server mode
        self.add_packages_to_environment(env_def, extra_packages)

        LOGGER.info("Writing environment file")
        with open(self.build_dir / "environment.yml", "w") as fh:
            fh.write(yaml.safe_dump(env_def))
        build_includes_path = (self.build_dir / "build-includes").resolve()
        LOGGER.info(f"Build includes path: {build_includes_path}")
        build_includes_path.mkdir()
        nb_dir = pathlib.Path(self.notebook).resolve().parent
        LOGGER.info(f"Notebook directory: {nb_dir}")
        if self.build_includes:
            for pathspec in self.build_includes:
                path = (nb_dir / pathlib.Path(pathspec)).resolve()
                LOGGER.info(f"Copying build include: {path}")
                if path.is_dir():
                    if path in build_includes_path.parents:
                        raise RuntimeError(
                            f"Build includes staging directory "
                            f"{build_includes_path} is inside build include "
                            f"source directory {path} -- "
                            "aborting build to avoid infinite recursive copy."
                        )
                    shutil.copytree(path, build_includes_path / path.name)
                elif path.is_file():
                    shutil.copy2(path, build_includes_path)
                else:
                    raise ValueError(
                        f"{path} is neither a file nor a directory"
                    )
        rti_dir = self.build_dir / "runtime-includes"
        if self.include_directory:
            rti_dir = (self.build_dir / "runtime-includes").resolve()
            LOGGER.info(f"Run-time includes directory: {rti_dir}")
            if nb_dir in rti_dir.parents:
                raise RuntimeError(
                    f"Run-time include staging directory {rti_dir} "
                    f"is inside notebook directory {nb_dir} "
                    "-- aborting build to avoid infinite recursive copy."
                )
            shutil.copytree(nb_dir, rti_dir, symlinks=True)
        else:
            rti_dir.mkdir()
        self.write_dockerfile(self.build_dir / "Dockerfile")
        return None if skip_build else self._build_image()

    @staticmethod
    def export_conda_env() -> dict:
        LOGGER.info("Exporting conda environment")
        executable = (
            shutil.which("conda")
            or shutil.which("mamba")
            or shutil.which("micromamba")
        )
        if not executable:
            raise RuntimeError(
                "No conda, mamba or micromamba executable available"
            )
        conda_process = subprocess.run(
            [executable, "env", "export"], capture_output=True
        )
        if conda_process.returncode != 0:
            LOGGER.error("Error exporting conda environment")
            LOGGER.error(conda_process.stdout.decode())
            LOGGER.error(conda_process.stderr.decode())
            conda_process.check_returncode()
        LOGGER.info("Reading environment definition")
        env_def = yaml.safe_load(conda_process.stdout)
        # Try to remove any dependencies installed from the local filesystem,
        # which would break environment creation within the container. This
        # won't work if some of these packages are required for the compute
        # code, but it's in any case questionable to base a compute engine on
        # non-released code.
        deps: list = env_def["dependencies"]
        pip_index, pip_map = next(
            (
                d
                for d in enumerate(deps)
                if isinstance(d[1], Mapping) and "pip" in d[1]
            ),
            (None, None),
        )
        pip_inspect = PipInspector()
        if pip_map:
            LOGGER.info("Checking pip dependencies")
            assert pip_index is not None
            nonlocals = []
            for pkg in pip_map["pip"]:
                if pip_inspect.is_local(pkg):
                    LOGGER.warning(
                        f'Omitting locally installed package "{pkg}" '
                        f"from environment"
                    )
                else:
                    nonlocals.append(pkg)
            if len(nonlocals) == 0:
                del deps[pip_index]
            else:
                pip_map["pip"] = nonlocals
        return env_def

    @staticmethod
    def add_packages_to_environment(
        conda_env: dict, packages: Iterable[str]
    ) -> dict:
        import re

        deps: list = conda_env["dependencies"]

        def pkg_match(spec: str, name: str) -> bool:
            if isinstance(spec, str):
                m = re.match("^[^ =<>!]*", spec)
                return (m.group() == name) if m else False
            else:
                return False

        def ensure_present(pkg_name: str):
            if not any(map(lambda d: pkg_match(d, pkg_name), deps)):
                deps.append(pkg_name)

        for package in packages:
            ensure_present(package)

        env_vars = conda_env.setdefault("variables", {})
        env_vars["XCENGINE_VERSION"] = xcengine.__version__
        return conda_env

    def _build_image(self) -> docker.models.images.Image:
        client = docker.from_env()
        LOGGER.info(f"Building image with tag {self.tag}...")
        try:
            image, logs = client.images.build(
                path=str(self.build_dir),
                tag=self.tag,
            )
        except BuildError as error:
            LOGGER.error(error.msg)
            for line in error.build_log:
                LOGGER.error(line)
            sys.exit(1)
        LOGGER.info("Docker image built.")
        return image

    def write_dockerfile(self, destination: pathlib.Path) -> None:
        LOGGER.info(f"Writing Dockerfile to {destination}...")
        LOGGER.info(f"Using base image {self.base_image}")
        destination.parent.mkdir(parents=True, exist_ok=True)
        with open(destination, "w") as fh:
            fh.write(textwrap.dedent(f"""\
            FROM {self.base_image}
            COPY --chown=mambauser:mambauser Dockerfile Dockerfile
            COPY --chown=mambauser:mambauser environment.yml environment.yml
            COPY --chown=mambauser:mambauser build-includes ./
            RUN micromamba install -y -n base -f environment.yml && \\
              micromamba clean --all --yes
            RUN micromamba env export --md5 >exact-environment.yml
            WORKDIR /home/mambauser
            COPY --chown=mambauser:mambauser runtime-includes ./
            COPY --chown=mambauser:mambauser user_code.py user_code.py
            COPY --chown=mambauser:mambauser execute.py execute.py
            COPY --chown=mambauser:mambauser parameters.yaml parameters.yaml
            COPY --chown=mambauser:mambauser parameters.py parameters.py
            COPY --chown=mambauser:mambauser util.py util.py
            ENTRYPOINT [ \\
              "/usr/local/bin/_entrypoint.sh", \\
              "python", \\
              "/home/mambauser/execute.py" \\
            ]
            """))

    def create_cwl(self):
        return self.script_creator.create_cwl(self.tag)


class ContainerRunner:

    def __init__(
        self,
        image: Image | str,
        output_dir: pathlib.Path | None,
        client: docker.DockerClient | None = None,
    ):
        self._client = client
        match image:
            case Image():
                self.image = image
            case str():
                self.image = self.client.images.get(image)
            case _:
                raise ValueError(
                    f'Invalid type "{type(image).__name__}" for image'
                )
        self.output_dir = output_dir

    @property
    def client(self):
        if self._client is None:
            self._client = docker.from_env()
        return self._client

    def run(
        self,
        run_batch: bool,
        host_port: int | None,
        from_saved: bool,
        keep: bool,
        script_args: list[str] | None = None,
    ):
        LOGGER.info(f"Running container from image {self.image.short_id}")
        LOGGER.info(f"Image tags: {' '.join(self.image.tags)}")
        assert isinstance(script_args, list) or script_args is None
        command = (
            ["python", "execute.py"]
            + (["--batch"] if run_batch else [])
            + (
                [
                    "--server",
                    "--xcube-viewer-api-url",
                    f"http://localhost:{host_port}",
                ]
                if host_port is not None
                else []
            )
            + (["--from-saved"] if from_saved else [])
            + (script_args if script_args is not None else [])
        )
        run_args: dict[str, Any] = dict(
            image=self.image, command=command, remove=False, detach=True
        )
        if host_port is not None:
            run_args["ports"] = {"8080": host_port}
        container: Container = self.client.containers.run(**run_args)
        LOGGER.info(f"Waiting for container {container.short_id} to complete.")
        default_sigint_handler = signal.getsignal(signal.SIGINT)

        def signal_hander(signum, frame):
            signal.signal(signal.SIGINT, default_sigint_handler)
            LOGGER.info(
                f"Caught SIGINT. Stopping container {container.short_id}"
            )
            container.stop()

        signal.signal(signal.SIGINT, signal_hander)
        while container.status in {"created", "running"}:
            LOGGER.debug(
                f"Waiting for {container.short_id} "
                f"(status: {container.status})"
            )
            time.sleep(2)
            container.reload()
        signal.signal(signal.SIGINT, default_sigint_handler)
        LOGGER.info(
            f'Container {container.short_id} has status "{container.status}".'
        )
        if self.output_dir:
            LOGGER.info(
                f"Copying results from container to {self.output_dir}..."
            )
            self.extract_output_from_container(container)
            LOGGER.info(f"Results copied.")
        if not keep:
            LOGGER.info(f"Removing container {container.short_id}...")
            container.remove(force=True)
            LOGGER.info(f"Container {container.short_id} removed.")

    @staticmethod
    def _tar_strip(member, path):
        member_1 = tarfile.data_filter(member, path)
        member_2 = member.replace(
            name=pathlib.Path(*pathlib.Path(member_1.path).parts[1:])
        )
        return member_2

    def extract_output_from_container(self, container: Container) -> None:
        # This assumes the image-defined CWD, so it won't work in EOAP mode,
        # but EOAP has its own protocol for data stage-in/out anyway.
        assert self.output_dir is not None
        bits, stat = container.get_archive("/home/mambauser/output")
        reader = io.BufferedReader(ChunkStream(bits))
        with tarfile.open(name=None, mode="r|", fileobj=reader) as tar_fh:
            tar_fh.extractall(self.output_dir, filter=self._tar_strip)


class ChunkStream(io.RawIOBase):
    """A binary stream backed by a generator of bytes objects"""

    def __init__(self, generator: Generator[bytes]):
        self.generator = generator
        self.remainder = None

    def readinto(self, bytebuffer):
        try:
            next_chunk = self.remainder or next(self.generator)
            data = next_chunk[: len(bytebuffer)]
            self.remainder = next_chunk[len(bytebuffer) :]
            bytebuffer[: len(data)] = data
            return len(data)
        except StopIteration:
            return 0

    def readable(self):
        return True


class PipInspector:
    """A simple wrapper around `pip inspect` output

    Provides a method to check whether a package was installed from the
    local filesystem.
    """

    def __init__(self) -> None:
        environment = os.environ.copy()
        for varname in "FORCE_COLOR", "CLICOLOR", "CLICOLOR_FORCE":
            environment.pop(varname, None)
        environment["NO_COLOR"] = "1"
        pip_process = subprocess.run(
            ["pip", "--no-color", "inspect"],
            capture_output=True,
            env=environment,
        )
        pip_packages = json.loads(pip_process.stdout)
        self.pkg_index: dict[str, dict] = {}
        for pkg_data in pip_packages["installed"]:
            self.pkg_index[pkg_data["metadata"]["name"]] = pkg_data

    def is_local(self, package_spec: str) -> bool:
        """Check if package was installed from local filesystem

        The heuristic used by this function is not guaranteed 100% accurate.

        :param package_spec: package name and optional version specifier, as
            output from "conda env export"
        :return: True iff the package was installed by pip from a local FS
        """

        package_name = package_spec.split("=")[0]
        # We also check the package name with "_"s replaced with "-",
        # since conda and pip package names often differ in this character.
        return self._is_local(package_name) or self._is_local(
            package_name.replace("_", "-")
        )

    def _is_local(self, package_name: str) -> bool:
        return (pkg_record := self.pkg_index.get(package_name, {})).get(
            "installer", ""
        ) == "pip" and pkg_record.get("direct_url", {"url": ""}).get(
            "url", ""
        ).startswith(
            "file://"
        )
