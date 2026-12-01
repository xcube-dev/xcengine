import datetime
import json
import os
import pathlib
import shutil
import signal
from subprocess import CompletedProcess, CalledProcessError
import threading
import time

import pytz
from io import BufferedReader
import yaml
import cwltool.load_tool

import pytest
from unittest.mock import Mock

import docker.models.images
import schema_salad.exceptions
from docker import DockerClient
from docker.models.containers import Container

import xcengine.core
import xcengine.parameters

from unittest.mock import MagicMock, patch

from xcengine.core import ChunkStream, ImageBuilder, ScriptCreator


@patch("xcengine.core.ScriptCreator.__init__")
@pytest.mark.parametrize("tag", [None, "bar"])
@pytest.mark.parametrize(
    "env_file_name", ["environment.yml", "foo.yaml", None]
)
@pytest.mark.parametrize("use_env_file_param", [False, True])
def test_image_builder_init(
    init_mock,
    tmp_path: pathlib.Path,
    tag: str | None,
    env_file_name: str | None,
    use_env_file_param: bool,
):
    nb_path = tmp_path / "foo.ipynb"
    nb_path.touch()
    if env_file_name is not None:
        environment_path = tmp_path / env_file_name
        environment_path.touch()
    else:
        environment_path = None
    build_path = tmp_path / "build"
    build_path.mkdir()
    init_mock.return_value = None
    ib = ImageBuilder(
        notebook=nb_path,
        environment=environment_path if use_env_file_param else None,
        build_dir=build_path,
        tag=tag,
    )
    assert ib.notebook == nb_path
    assert ib.build_dir == build_path
    expected_env = (
        environment_path
        if (use_env_file_param or env_file_name == "environment.yml")
        else None
    )
    assert ib.environment == expected_env
    if tag is None:
        assert abs(
            datetime.datetime.now(datetime.UTC)
            - pytz.utc.localize(
                datetime.datetime.strptime(
                    ib.tag, nb_path.stem + ":" + ImageBuilder.tag_format
                )
            )
        ) < datetime.timedelta(seconds=10)
    else:
        assert ib.tag == tag
    init_mock.assert_called_once_with(nb_path)


def test_runner_init_invalid_image_type():
    with pytest.raises(ValueError, match='Invalid type "int"'):
        # noinspection PyTypeChecker
        xcengine.core.ContainerRunner(666, pathlib.Path("/foo"))


@patch("docker.from_env")
@pytest.mark.parametrize("pass_client", [False, True])
def test_runner_init_with_string(from_env_mock, pass_client):
    image_name = "foo"
    image_mock = Mock(docker.models.images.Image)
    client_mock = Mock(docker.client.DockerClient)
    from_env_mock.return_value = client_mock

    def get_mock(name):
        assert name == image_name
        return image_mock

    client_mock.images.get = get_mock
    runner = xcengine.core.ContainerRunner(
        image_name,
        pathlib.Path("/foo"),
        client=client_mock if pass_client else None,
    )
    assert image_mock == runner.image


def test_runner_init_with_image():
    runner = xcengine.core.ContainerRunner(
        image := Mock(docker.models.images.Image), pathlib.Path("/foo")
    )
    assert runner.image == image


@pytest.mark.parametrize("keep", [False, True])
def test_runner_run_keep(keep: bool):
    runner = xcengine.core.ContainerRunner(
        image := Mock(docker.models.images.Image),
        None,
        client := Mock(DockerClient),
    )
    image.tags = []
    client.containers.run.return_value = (container := MagicMock(Container))
    container.status = "exited"
    runner.run(False, 8080, False, keep)
    if keep:
        container.remove.assert_not_called()
    else:
        container.remove.assert_called_once_with(force=True)


@pytest.mark.parametrize(
    "script_args", [None, [], ["--foo", "--bar", "42", "--baz", "somestring"]]
)
@pytest.mark.parametrize("run_batch", [False, True])
def test_runner_extra_args(script_args: list[str] | None, run_batch: bool):
    runner = xcengine.core.ContainerRunner(
        image := Mock(docker.models.images.Image),
        None,
        client := Mock(DockerClient),
    )
    image.tags = []
    client.containers.run.return_value = (container := MagicMock(Container))
    container.status = "exited"
    runner.run(
        run_batch=run_batch,
        host_port=None,
        from_saved=False,
        keep=False,
        script_args=script_args,
    )
    run_args = client.containers.run.call_args
    expected_run_args = ["--batch"] if run_batch else []
    expected_script_args = [] if script_args is None else script_args
    command = run_args[1]["command"]
    assert (
        command
        == ["python", "execute.py"] + expected_run_args + expected_script_args
    )


def test_runner_sigint():
    runner = xcengine.core.ContainerRunner(
        image := Mock(docker.models.images.Image),
        None,
        client := Mock(DockerClient),
    )
    image.tags = []
    client.containers.run.return_value = (container := Mock(Container))
    container.status = "running"

    def container_stop():
        container.status = "stopped"

    container.stop = container_stop
    pid = os.getpid()

    old_alarm_handler = signal.getsignal(signal.SIGALRM)

    class AlarmException(Exception):
        pass

    def alarm_handler(signum, frame):
        raise AlarmException()

    signal.signal(signal.SIGALRM, alarm_handler)

    def interrupt_process():
        time.sleep(1)  # allow one second for runner to start
        os.kill(pid, signal.SIGINT)

    thread = threading.Thread(target=interrupt_process, daemon=True)
    thread.start()

    signal.alarm(5)
    try:
        # Should trap imminent SIGINT from interrupt_process and exit quickly
        runner.run(False, 8080, False, False)
    except AlarmException:
        # time-out, exception raised by alarm_handler
        # We need a time-out so that the test fails rather than hanging.
        assert False, "Container did not stop on SIGINT"
    finally:
        # Reset the alarm handler and cancel the alarm to avoid affecting
        # subsequent tests.
        signal.signal(signal.SIGALRM, old_alarm_handler)
        signal.alarm(0)
    assert container.status == "stopped"


def test_runner_extract_output_from_container(tmp_path):
    runner = xcengine.core.ContainerRunner(
        image := Mock(docker.models.images.Image),
        tmp_path,
        client := Mock(DockerClient),
    )
    image.tags = []

    def byte_generator():
        b = (pathlib.Path(__file__).parent / "data" / "data.tar").read_bytes()
        yield b

    container = MagicMock()
    container.get_archive.return_value = byte_generator(), None
    client.containers.run.return_value = container
    runner.run(False, 8080, False, False)
    assert (tmp_path / "foo").read_text() == "bar\n"


@patch("xcengine.core.subprocess.run")
def test_pip(mock_run):
    pip_output = {
        "version": "1",
        "pip_version": "24.3.1",
        "installed": [
            {"metadata": {"name": "pyfiglet"}, "installer": "pip"},
            {
                "metadata": {"name": "xrlint"},
                "direct_url": {"url": "file:///home/pont/loc/repos/xrlint"},
                "installer": "pip",
            },
            {"metadata": {"name": "setuptools"}},
            {
                "metadata": {"name": "pip"},
                "direct_url": {
                    "url": "file:///home/conda/feedstock_root/build_artifacts/pip_1734466185654/work"
                },
                "installer": "conda",
            },
            {"metadata": {"name": "textdistance"}, "installer": "pip"},
        ],
    }
    mock = MagicMock()
    mock.configure_mock(stdout=json.dumps(pip_output))
    mock_run.return_value = mock
    inspector = xcengine.core.PipInspector()
    assert inspector.is_local("xrlint")
    assert not inspector.is_local("pyfiglet")
    assert not inspector.is_local("textdistance")
    assert not inspector.is_local("pip")
    assert not inspector.is_local("setuptools")


def test_chunk_stream():
    chunks = ["123", "456", "789", "abc"]
    expected = "".join(chunks).encode()
    bytegen = (chunk.encode() for chunk in chunks)
    chunk_stream = ChunkStream(bytegen)
    assert chunk_stream.readable()
    assert BufferedReader(chunk_stream).read() == expected


def test_script_creator_init_with_parameters():
    script_creator = ScriptCreator(
        pathlib.Path(__file__).parent / "data" / "paramtest.ipynb"
    )
    assert script_creator.nb_params.params == {
        "parameter_1": (int, 6),
        "parameter_2": (str, "default value"),
    }


def test_script_creator_init_no_parameters():
    script_creator = ScriptCreator(
        pathlib.Path(__file__).parent / "data" / "noparamtest.ipynb"
    )
    assert script_creator.nb_params.params == {}


@pytest.mark.parametrize("clear", [True, False])
def test_script_creator_convert_notebook_to_script(tmp_path, clear):
    (output_dir := tmp_path / "output").mkdir()
    extraneous_filename = "foo"
    (output_dir / extraneous_filename).touch()
    script_creator = ScriptCreator(
        pathlib.Path(__file__).parent / "data" / "paramtest.ipynb"
    )
    script_creator.convert_notebook_to_script(output_dir, clear)
    filenames = {
        "user_code.py",
        "execute.py",
        "parameters.py",
        "parameters.yaml",
        "util.py",
    } | (set() if clear else {extraneous_filename})
    expected = {output_dir / f for f in filenames}
    assert set(output_dir.iterdir()) == expected
    # TODO test execution as well?


@pytest.mark.parametrize("nb_name", ["noparamtest", "paramtest"])
def test_script_creator_cwl(tmp_path, nb_name):
    nb_path = pathlib.Path(__file__).parent / "data" / f"{nb_name}.ipynb"
    script_creator = ScriptCreator(nb_path)
    image_tag = "foo"
    cwl_path = tmp_path / "test.cwl"
    cwl = script_creator.create_cwl(image_tag)
    with open(cwl_path, "w") as fh:
        yaml.dump(cwl, fh)
    loading_context, workflowobj, uri = cwltool.load_tool.fetch_document(
        str(cwl_path)
    )
    try:
        cwltool.load_tool.resolve_and_validate_document(
            loading_context, workflowobj, uri
        )
    except schema_salad.exceptions.ValidationException:
        pytest.fail("CWL validation failed")
    graph = cwl["$graph"]
    cli_tools = [n for n in graph if n["class"] == "CommandLineTool"]
    assert len(cli_tools) == 1
    cli_tool = cli_tools[0]
    assert (
        cli_tool["requirements"]["DockerRequirement"]["dockerPull"]
        == image_tag
    )
    assert cli_tool["hints"]["DockerRequirement"]["dockerPull"] == image_tag
    workflows = [n for n in graph if n["class"] == "Workflow"]
    assert len(workflows) == 1
    workflow = workflows[0]
    assert workflow["id"] == (
        nb_path.stem if nb_name == "noparamtest" else "my-workflow"
    )


def test_script_creator_notebook_config():
    nb_path = pathlib.Path(__file__).parent / "data" / "paramtest.ipynb"
    script_creator = ScriptCreator(nb_path)
    config = script_creator.nb_params.config
    assert config["environment_file"] == "my-environment.yml"
    assert config["container_image_tag"] == "my-tag"


def test_script_creator_notebook_config_http(httpserver):
    http_path = "/mynotebook.ipynb"
    nb_path = pathlib.Path(__file__).parent / "data" / "paramtest.ipynb"
    httpserver.expect_request(http_path).respond_with_data(
        nb_path.read_bytes()
    )
    script_creator = ScriptCreator(httpserver.url_for(http_path))
    config = script_creator.nb_params.config
    assert config["environment_file"] == "my-environment.yml"
    assert config["container_image_tag"] == "my-tag"


def test_image_builder_notebook_config(tmp_path):
    nb_path = pathlib.Path(__file__).parent / "data" / "paramtest.ipynb"
    image_builder = ImageBuilder(nb_path, None, tmp_path, None)
    config = image_builder.script_creator.nb_params.config
    assert config["environment_file"] == "my-environment.yml"
    assert config["container_image_tag"] == "my-tag"


def test_image_builder_write_dockerfile(tmp_path):
    nb_path = pathlib.Path(__file__).parent / "data" / "paramtest.ipynb"
    image_builder = ImageBuilder(nb_path, None, tmp_path, None)
    image_builder.write_dockerfile(
        dockerfilepath := tmp_path / "as-yet-nonexistent-dir" / "Dockerfile"
    )
    with open(dockerfilepath) as fh:
        content = fh.read()
        assert content.startswith("FROM ")
        assert "\nENTRYPOINT " in content


@patch("docker.from_env")
@pytest.mark.parametrize("env_type", ["none", "local", "http"])
@pytest.mark.parametrize("skip_build", [False, True])
@pytest.mark.parametrize("with_eoap", [False, True])
@pytest.mark.parametrize("with_xcube", [False, True])
@pytest.mark.parametrize("pystac_in_deps", [False, True])
@pytest.mark.parametrize("xcube_in_deps", [False, True])
def test_image_builder_build_dir(
    from_env_mock,
    tmp_path,
    httpserver,
    env_type,
    skip_build,
    with_eoap,
    with_xcube,
    pystac_in_deps,
    xcube_in_deps,
):
    client_mock = Mock(docker.client.DockerClient)
    client_mock.images.build.return_value = None, None
    from_env_mock.return_value = client_mock

    build_dir = tmp_path / "build"
    build_env_path = tmp_path / "env2.yaml"
    xarray_dep = "xarray >=2024.7"
    env_def = {
        "name": "foo",
        "channels": "bar",
        "dependencies": ["python >=3.13", xarray_dep, "baz >=42.0"]
        + (["pystac"] if pystac_in_deps else [])
        + (["xcube"] if xcube_in_deps else []),
    }
    build_env_path.write_text(yaml.safe_dump(env_def))
    env_http = "/env2.yaml"

    match env_type:
        case "none":
            env_param = None
        case "local":
            env_param = build_env_path
        case "http":
            httpserver.expect_request(env_http).respond_with_data(
                build_env_path.read_bytes()
            )
            env_param = httpserver.url_for(env_http)
        case _:
            raise RuntimeError(f"Unknown env type {env_type}")

    image_builder = ImageBuilder(
        pathlib.Path(__file__).parent / "data" / "paramtest.ipynb",
        env_param,
        build_dir,
        None,
    )
    image_builder.build(
        skip_build=skip_build, with_eoap=with_eoap, with_xcube=with_xcube
    )
    if skip_build:
        from_env_mock.assert_not_called()
    else:
        client_mock.images.build.assert_called()
    build_env_path = build_dir / "environment.yml"
    assert build_env_path.is_file()
    output_env = yaml.safe_load(build_env_path.read_text())
    assert {"name", "channels", "dependencies", "variables"} <= set(output_env)
    assert type(output_env["variables"]["XCENGINE_VERSION"]) is str
    assert (build_dir / "runtime-includes" / "data.tar").is_file()
    assert (
        build_dir / "build-includes" / "mylocalpackage" / "pyproject.toml"
    ).is_file()
    if env_type != "none":
        assert output_env["name"] == env_def["name"]
        assert output_env["channels"] == env_def["channels"]

        output_deps = set(output_env["dependencies"])
        input_deps = set(env_def["dependencies"])
        assert output_deps >= input_deps
        assert "pyyaml" in output_deps
        assert ("pystac" in output_deps) == pystac_in_deps or with_eoap
        assert ("xcube" in output_deps) == xcube_in_deps or with_xcube
        assert xarray_dep in output_deps
        assert ({"zarr", "netcdf4"} < output_deps) == with_eoap

    cwl = image_builder.create_cwl()
    assert "cwlVersion" in cwl


def test_image_builder_nonexistent_dep(tmp_path):
    image_builder = ImageBuilder(
        pathlib.Path(__file__).parent / "data" / "nonexistent-build-dep.ipynb",
        pathlib.Path(__file__).parent / "data" / "my-environment.yml",
        tmp_path / "build",
        None,
    )
    with pytest.raises(ValueError):
        image_builder.build(skip_build=True, with_eoap=True, with_xcube=False)


def test_image_builder_build_dir_in_notebook_dir(tmp_path):
    nbdir = tmp_path / "nbdir"
    shutil.copytree(pathlib.Path(__file__).parent / "data", nbdir)
    (build_dir := nbdir / "build").mkdir()

    image_builder = ImageBuilder(
        nbdir / "include-dir.ipynb",
        nbdir / "my-environment.yml",
        build_dir,
        None,
    )
    with pytest.raises(RuntimeError) as e:
        image_builder.build(skip_build=True, with_eoap=True, with_xcube=False)
        assert "aborting build" in str(e.value) in e


def test_image_builder_build_dir_in_build_deps_dir(tmp_path):
    nbdir = tmp_path / "nbdir"
    shutil.copytree(pathlib.Path(__file__).parent / "data", nbdir)
    (build_dir := nbdir / "mylocalpackage" / "build").mkdir()
    image_builder = ImageBuilder(
        nbdir / "build-includes.ipynb",
        nbdir / "my-environment.yml",
        build_dir,
        None,
    )
    with pytest.raises(RuntimeError) as e:
        image_builder.build(skip_build=True, with_eoap=True, with_xcube=False)
        assert "aborting build" in str(e.value) in e


@pytest.mark.parametrize(
    "additions", [[], ["xcube"], ["xcube=1.2"], ["xcube>1.1"], ["xcube >=1"]]
)
def test_add_packages_to_environment(additions):
    import re

    conda_env = {
        "name": "foo",
        "channels": ["conda-forge"],
        "dependencies": ["python >=3.11", "somepackage"] + additions,
    }
    ImageBuilder.add_packages_to_environment(conda_env, ["xcube"])

    def pkg_name(pkg_spec: str) -> str:
        return re.match("^[^ =<>!]*", pkg_spec).group()

    assert list(map(pkg_name, conda_env["dependencies"])).count("xcube") == 1


@patch("shutil.which")
def test_export_conda_env_no_executable(which_mock):
    which_mock.return_value = None
    with pytest.raises(RuntimeError, match="No conda"):
        ImageBuilder.export_conda_env()


@patch("subprocess.run")
def test_export_conda_env_conda_error(subprocess_mock):
    def run_mock(arg_list, **kwargs):
        return CompletedProcess(
            args=arg_list, returncode=1, stdout=b"foo", stderr=b"bar"
        )

    subprocess_mock.side_effect = run_mock
    with pytest.raises(CalledProcessError):
        ImageBuilder.export_conda_env()
