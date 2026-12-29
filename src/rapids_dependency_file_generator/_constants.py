cli_name = "rapids-dependency-file-generator"

default_channels = [
    "rapidsai",
    "rapidsai-nightly",
    "conda-forge",
]

default_conda_dir = "conda/environments"
default_requirements_dir = "python"
default_constraints_dir = "python"
default_pyproject_dir = "python"
default_pixi_dir = "."
default_requires_pixi = ">=0.87.0"
default_dependency_file_path = "dependencies.yaml"
