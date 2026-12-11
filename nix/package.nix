{ lib, python3Packages }:
python3Packages.buildPythonApplication {
  pname = "gpu-broker";
  version = "0.1.0";
  pyproject = true;
  src = lib.fileset.toSource {
    root = ../.;
    fileset = lib.fileset.unions [
      ../pyproject.toml
      ../README.md
      ../config.example.toml
      ../src
      ../tests
    ];
  };
  build-system = [ python3Packages.hatchling ];
  nativeCheckInputs = [ python3Packages.pytestCheckHook ];
  meta = {
    description = "GPU lease broker with a dashboard and an MCP server";
    license = lib.licenses.mit;
    mainProgram = "gpu-broker";
  };
}
