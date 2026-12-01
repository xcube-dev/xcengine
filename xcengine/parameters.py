import builtins
import contextlib
import logging
import os
import pathlib
import typing
from typing import Any, ClassVar, cast

import yaml

LOGGER = logging.getLogger(__name__)
logging.basicConfig(level=logging.INFO)


class NotebookParameters:
    """
    Represents the parameters supported by an xcengine-generated script.
    Typically, an instance will be generated either from notebook code using
    `from_code` method when a script is generated, or from a pre-generated YAML
    file using `from_yaml_file` when the generated script is run. A
    `NotebookParameters` instance can generate the required CWL boilerplate
    for an EOAP supporting its parameters, and parse environment variables
    and command-line arguments to set parameters at run-time.

    For any boolean parameter <PARAM>, NotebookParameters will support a
    corresponding inverted parameter no_<PARAM> (unless it already exists),
    allowing boolean parameters with a default value of `True` to be disabled
    by specifying the relevant "no_" parameter via environment variable,
    command line (for which the prefix becomes "no-"), or CWL parameter.
    """

    # Parameters corresponding to input notebook or YAML file
    params: dict[str, tuple[type | str, Any]]
    # Parameters including generated inverted boolean parameters
    params_and_inversions: dict[str, tuple[type | str, Any]]
    cwl_params: dict[str, tuple[type | str, Any]]
    dataset_inputs: list[str]
    config: dict[str, Any]
    config_var_name: ClassVar[str] = "xcengine_config"
    env_var_prefix: ClassVar[str] = "xce_"
    stage_in_parameter: str | None = None

    def __init__(
        self,
        params: dict[str, tuple[type | str, Any]],
        config: dict[str, Any] | None = None,
        stage_in_parameter: str | None = None
    ):
        self.params = params
        self.params_and_inversions = self.add_inversions()
        self.config = {} if config is None else config
        if stage_in_parameter:
            self.stage_in_parameter = stage_in_parameter
        self.make_cwl_params()

    def add_inversions(self):
        params_and_inversions = self.params.copy()
        for p, (type_, default_) in self.params.items():
            if type_ is bool:
                inverted = "no_" + p
                if inverted not in self.params:
                    # The default for the "no_<x>"-parameter must always
                    # be False. If it's True, the CWL runner will always
                    # supply the "--no-<x>" argument to the script, so
                    # <x> will always be False in the Python code.
                    params_and_inversions[inverted] = (bool, False)
        return params_and_inversions

    def make_cwl_params(self) -> None:
        self.dataset_inputs = []
        self.cwl_params = {}
        for param_name in self.params:
            type_, default = self.params[param_name]
            if self._is_xarray_dataset(type_):
                self.dataset_inputs.append(param_name)
            else:
                self.cwl_params[param_name] = self.cwl_type(type_), default
        if self.dataset_inputs and self.stage_in_parameter:
            self.cwl_params[self.stage_in_parameter] = "Directory", None

    @classmethod
    def from_code(
        cls,
        code: str,
        setup_code: str | None = None,
        cwd: pathlib.Path | None = None,
    ) -> "NotebookParameters":
        variables = cls.extract_variables(code, setup_code, cwd)
        config = variables.pop(cls.config_var_name, (None, None))
        if config[1] is not None:
            if type(config[1]) is not dict:
                raise TypeError("Configuration variable must be a dict")
            if not all(type(k) is str for k in cast(dict, config[1]).keys()):
                raise TypeError("Configuration dict keys must be strings")
        return cls(variables, cast(dict[str, Any], config[1]))

    @classmethod
    def from_yaml(cls, yaml_content: str | typing.IO) -> "NotebookParameters":
        input_data = yaml.safe_load(yaml_content)

        def convert_type(yaml_spec: str) -> type | str:
            match yaml_spec:
                case "int" | "float" | "bool" | "str":
                    return eval(yaml_spec, globals(), {})
                case "Dataset":
                    import xarray as xr
                    return eval(yaml_spec, globals(), {"Dataset": xr.Dataset})
                case "Directory":
                    return "Directory"
            raise ValueError(f'Unknown type in YAML: "{yaml_spec}"')

        return cls(
            {
                k: (
                    convert_type(v["type"]),
                    v["default"],
                )
                for k, v in input_data.items()
            }
        )

    @classmethod
    def from_yaml_file(cls, path: str | os.PathLike) -> "NotebookParameters":
        with open(path, "r") as fh:
            return cls.from_yaml(fh)

    @classmethod
    def extract_variables(
        cls,
        code: str,
        setup_code: str | None = None,
        cwd: pathlib.Path | None = None,
    ) -> dict[str, tuple[type | str, Any]]:
        if cwd is None:
            return cls._extract_variables(code, setup_code)
        else:
            LOGGER.info(f"Using CWD {cwd} for parameter extraction")
            path_setup = (
                f"import sys\n" f"sys.path.insert(0, '{cwd.resolve()}')\n\n"
            )
            with contextlib.chdir(cwd):
                return cls._extract_variables(
                    code, path_setup + (setup_code or "")
                )

    @classmethod
    def _extract_variables(
        cls, code: str, setup_code: str | None = None
    ) -> dict[str, tuple[type | str, Any]]:
        import os

        LOGGER.info(f"CWD: {os.getcwd()}")
        if setup_code is None:
            LOGGER.info("No setup code")
            locals_: dict[str, object] = {}
            old_locals = {}
        else:
            import re

            setup_summary = re.sub("[\n\r]", " / ", setup_code)
            if len(setup_summary) > 40:
                setup_summary = f"{setup_summary[:19]}...{setup_summary[-18:]}"
            LOGGER.info(f"Setup code: {setup_summary}")
            exec(setup_code, globals(), locals_ := {})
            old_locals = locals_.copy()
        exec(code, globals(), locals_)
        annotations = cls.read_annotations(code)
        new_vars = locals_.keys() - old_locals.keys()
        new_var_dict = {
            k: cls.make_param_tuple(k, locals_[k])
            for k in new_vars
            if not k.startswith("__")
        }
        for k in new_var_dict:
            if k in annotations and annotations[k] == "'EOInput'":
                old_var = new_var_dict[k]
                new_var_dict[k] = ("Directory", old_var[1])
        return dict(sorted(new_var_dict.items()))

    @classmethod
    def make_param_tuple(cls, key: str, value: Any) -> tuple[type | str, Any]:
        return (
            t := type(value),
            (
                value
                if t in {int, float, str, bool} or key == cls.config_var_name
                else None
            ),
        )

    def get_cwl_workflow_inputs(self) -> dict[str, dict[str, Any]]:
        return {
            var_name: self.get_cwl_workflow_input(var_name)
            for var_name in self.params_and_inversions
        }

    def get_cwl_step_inputs(self) -> dict[str, str]:
        return {var_name: var_name for var_name in self.params_and_inversions}

    def get_cwl_commandline_inputs(self) -> dict[str, dict[str, Any]]:
        return {
            var_name: self.get_cwl_commandline_input(var_name)
            for var_name in self.params_and_inversions
        }

    def get_cwl_workflow_input(self, var_name: str) -> dict[str, Any]:
        type_, default_ = self.params_and_inversions[var_name]
        return {
            "label": var_name,
            "doc": var_name,
            "type": self.cwl_type(type_),
            "default": (
                {"class": "Directory", "location": default_}
                if type_ == "Directory"
                else default_
            ),
        }

    def get_cwl_commandline_input(self, var_name: str) -> dict[str, Any]:
        return self.get_cwl_workflow_input(var_name) | {
            "inputBinding": {"prefix": f'--{var_name.replace("_", "-")}'}
        }

    def to_yaml(self) -> str:
        def dump_type(type_: type | str) -> str:
            match type_:
                case type():
                    return type_.__name__
                case str():
                    return type_
                case _:
                    raise TypeError(f"Unhandled type {type_} for YAML export")

        return yaml.safe_dump(
            {
                name: {"type": dump_type(type_), "default": default_}
                for name, (type_, default_) in self.params.items()
            }
        )

    def read_params_combined(
        self, cli_args: list[str] | None
    ) -> dict[str, Any]:
        params = self.read_params_from_env()
        if cli_args:
            params.update(self.read_params_from_cli(cli_args))
        return params

    def read_params_from_env(self) -> dict[str, Any]:
        values = {}

        def parse_value(param_type, env_var_value):
            return (
                env_var_value.lower() not in {"false", "0", ""}
                if param_type is bool
                else param_type(env_var_value)
            )

        for param_name, (type_, _) in self.params.items():
            var_name = self.env_var_prefix + param_name
            if var_name in os.environ:
                values[param_name] = parse_value(type_, os.environ[var_name])
        for (
            inv_param_name,
            param_name,
        ) in self.inverted_boolean_params().items():
            inv_var_name = self.env_var_prefix + inv_param_name
            if inv_var_name in os.environ:
                values[param_name] = not parse_value(
                    self.params[param_name][0], os.environ[inv_var_name]
                )

        return values

    def read_params_from_cli(self, args: list[str]) -> dict[str, Any]:
        values = {}

        def make_arg_name(param_name: str) -> str:
            return "--" + param_name.replace("_", "-")

        for param_name, (type_, _) in self.params.items():
            arg_name = make_arg_name(param_name)
            if arg_name in args and not self._is_xarray_dataset(type_):
                match type_:
                    case builtins.bool:
                        values[param_name] = True
                    case "Directory":
                        values[param_name] = args[args.index(arg_name) + 1]
                    case _:
                        values[param_name] = type_(
                            args[args.index(arg_name) + 1]
                        )
        for (
            inverted_name,
            plain_name,
        ) in self.inverted_boolean_params().items():
            arg_name = make_arg_name(inverted_name)
            if arg_name in args:
                # An inverted parameter overrides the corresponding "plain"
                # parameter by design: if the plain parameter has a default
                # of True, the CWL runner will always supply it as a CLI
                # argument, so the inverted parameter must take precedence
                # to allow the user to set the underlying variable to False.
                values[plain_name] = False


        sip = self.stage_in_parameter
        if sip in self.cwl_params and f"--{sip}" in args:
            self.read_datasets_from_product(
                args[args.index(f"--{sip}") + 1], values
            )
        return values

    def inverted_boolean_params(self) -> dict[str, str]:
        result = {}
        for param_name, (type_, default_) in self.params.items():
            if type_ is bool:
                inverted_name = "no_" + param_name
                if inverted_name not in self.params:
                    result[inverted_name] = param_name
        return result

    def read_datasets_from_product(
        self, stage_in: pathlib.Path | str, values: dict[str, Any]
    ) -> None:
        stage_in_path = pathlib.Path(stage_in)
        catalog_path = stage_in_path / "catalog.json"
        if not catalog_path.is_file():
            raise RuntimeError(
                f"Stage-in directory {stage_in_path} does not contain a "
                f'"catalog.json" file.'
            )
        import pystac

        catalog = pystac.Catalog.from_file(catalog_path)
        item_links = [link for link in catalog.links if link.rel == "item"]
        expected_names = set(self.dataset_inputs)
        provided_names = {
            pystac.Item.from_file(stage_in_path / link.href).id
            for link in item_links
        }
        if (extra := provided_names - expected_names) != set():
            LOGGER.warning(
                f"Unexpected item(s) in stage-in catalogue: {', '.join(extra)}"
            )
        if (missing := expected_names - provided_names) != set():
            raise RuntimeError(
                f"Expected item(s) missing in stage-in catalogue: "
                f"{', '.join(missing)}"
            )
        for param_name, (type_, _) in self.params.items():
            if self._is_xarray_dataset(type_):
                values[param_name] = self.read_staged_in_dataset(
                    stage_in_path, catalog, param_name
                )

    @staticmethod
    def read_staged_in_dataset(
        stage_in_path: pathlib.Path,
        catalog: "pystac.Catalog",
        param_name: str,
    ) -> Any:
        import pystac
        import xarray as xr

        item_links = [link for link in catalog.links if link.rel == "item"]
        item = next(
            filter(
                lambda i: i.id == param_name,
                (
                    pystac.Item.from_file(stage_in_path / link.href)
                    for link in item_links
                ),
            )
        )
        asset = next(
            a for a in item.assets.values() if "data" in (a.roles or [])
        )
        return xr.open_dataset(stage_in_path / asset.href)

    @staticmethod
    def cwl_type(type_: type | str) -> str:
        try:
            # noinspection PyTypeChecker
            return {
                int: "long",
                float: "double",
                str: "string",
                bool: "boolean",
                "Directory": "Directory",
            }[type_]
        except KeyError:
            raise ValueError(f"Unhandled type {type_}")

    @staticmethod
    def read_annotations(code: str) -> dict[str, str]:
        import ast

        return {
            ast.unparse(node.target): ast.unparse(node.annotation)
            for node in ast.walk(ast.parse(code))
            if isinstance(node, ast.AnnAssign)
        }

    @staticmethod
    def _is_xarray_dataset(type_: Any):
        # Check type without requiring xarray in the environment.
        # For now, we don't support subtypes, just explicit xr.Dataset.
        try:
            return type_.__name__ == "Dataset" and type_.__module__ == "xarray.core.dataset"
        except AttributeError:
            return False
