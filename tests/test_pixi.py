from pathlib import Path
from textwrap import dedent

import pytest
import tomlkit

from rapids_dependency_file_generator import _config
from rapids_dependency_file_generator._cli import main
from rapids_dependency_file_generator._pixi import (
    CondaSpec,
    PypiSpec,
    infer_glibc_version,
    map_arch_to_subdir,
    normalize_channel,
    parse_conda_spec,
    parse_dependencies_for_include,
    parse_pypi_spec,
    sanitize_environment_name,
)
from rapids_dependency_file_generator._rapids_dependency_file_generator import (
    HEADER,
    delete_existing_files,
    get_filename,
    get_output_dir,
    make_dependency_file,
    make_dependency_files,
)


@pytest.mark.parametrize(
    ("spec", "expected"),
    [
        ("ninja", CondaSpec(name="ninja", version="*")),
        ("cmake>=4.3,<4.5", CondaSpec(name="cmake", version=">=4.3,<4.5")),
        ("libcudf==27.2.*,>=0.0.0a0", CondaSpec(name="libcudf", version="27.2.*,>=0.0.0a0")),
        ("cuda-version=13.4", CondaSpec(name="cuda-version", version="=13.4")),
        ("gcc_linux-64=14.*", CondaSpec(name="gcc_linux-64", version="14.*")),
        ("g++_linux-64=14.*", CondaSpec(name="g++_linux-64", version="14.*")),
        ("g++_linux-aarch64=14.*", CondaSpec(name="g++_linux-aarch64", version="14.*")),
        ("libstdc++-ng>=12", CondaSpec(name="libstdc++-ng", version=">=12")),
        ("sysroot_linux-64==2.28", CondaSpec(name="sysroot_linux-64", version="==2.28")),
        ("polars==2.2.*", CondaSpec(name="polars", version="2.2.*")),
        ("pytest-rerunfailures!=16.0.0", CondaSpec(name="pytest-rerunfailures", version="!=16.0.0")),
        ("pkg >=1.0", CondaSpec(name="pkg", version=">=1.0")),
        ("pkg >= 1.0, < 2.0", CondaSpec(name="pkg", version=">=1.0,<2.0")),
        ("pkg= 1.2", CondaSpec(name="pkg", version="=1.2")),
        ("pkg=1.2 py312_0", CondaSpec(name="pkg", version="=1.2", build="py312_0")),
        ("libxgboost=*=cuda*", CondaSpec(name="libxgboost", version="*", build="cuda*")),
        ("pkg=1.2=py312_0", CondaSpec(name="pkg", version="1.2", build="py312_0")),
        ("pkg==1.2=py312_0", CondaSpec(name="pkg", version="==1.2", build="py312_0")),
        ("pkg 1.2.* cuda*", CondaSpec(name="pkg", version="1.2.*", build="cuda*")),
        ("conda-forge::pkg>=1.0", CondaSpec(name="pkg", version=">=1.0", channel="conda-forge")),
        ("conda-forge::pkg", CondaSpec(name="pkg", version="*", channel="conda-forge")),
        ("conda-forge/linux-64::pkg>=1.0", CondaSpec(name="pkg", version=">=1.0", channel="conda-forge/linux-64")),
        ("pkg>=1!2.0", CondaSpec(name="pkg", version=">=1!2.0")),
        ("pkg==1!2.0.*", CondaSpec(name="pkg", version="1!2.0.*")),
    ],
)
def test_parse_conda_spec_valid(spec: str, expected: CondaSpec) -> None:
    assert parse_conda_spec(spec) == expected


@pytest.mark.parametrize(
    ("spec", "match"),
    [
        ("", "Empty conda requirement"),
        ("   ", "Empty conda requirement"),
        (">=1.0", "expected a package name"),
        ("::pkg", "Malformed channel-prefixed conda requirement"),
        ("conda-forge::", "Malformed channel-prefixed conda requirement"),
        ("pkg=", "trailing '=' has no version specifier"),
        ("pkg=1.0=", "Malformed conda build string"),
        ("pkg=1.0=a=b", "multiple build '=' delimiters"),
        ("pkg=1.2 b1 extra", "whitespace-separated constraint tokens"),
        ("pkg[extra]", "unexpected constraint syntax"),
        ("pkg>=1.0,", "Empty version clause"),
        ("pkg 1.0 b1 extra", "whitespace-separated constraint tokens"),
    ],
)
def test_parse_conda_spec_malformed_raises(spec: str, match: str) -> None:
    with pytest.raises(ValueError, match=match):
        parse_conda_spec(spec)


@pytest.mark.parametrize(
    ("spec", "expected"),
    [
        ("nvidia-sphinx-theme", PypiSpec(name="nvidia-sphinx-theme", version="*")),
        ("polars-iceberg>=0.1.0", PypiSpec(name="polars-iceberg", version=">=0.1.0")),
        ("pkg==2.2.*", PypiSpec(name="pkg", version="==2.2.*")),
        ("pkg>=1!2.0", PypiSpec(name="pkg", version=">=1!2.0")),
        ("tensorflow[and-cuda]", PypiSpec(name="tensorflow", version="*", extras=("and-cuda",))),
        ("pkg[a, b]>=1.0,<2.0", PypiSpec(name="pkg", version=">=1.0,<2.0", extras=("a", "b"))),
        (
            "pkg @ https://example.com/pkg-1.0-py3-none-any.whl",
            PypiSpec(name="pkg", url="https://example.com/pkg-1.0-py3-none-any.whl"),
        ),
        (
            "pkg @ git+https://github.com/org/repo.git",
            PypiSpec(name="pkg", git="https://github.com/org/repo.git"),
        ),
        (
            "pkg[extra] @ git+https://github.com/org/repo.git@main#subdirectory=python",
            PypiSpec(
                name="pkg",
                extras=("extra",),
                git="https://github.com/org/repo.git",
                rev="main",
                subdirectory="python",
            ),
        ),
    ],
)
def test_parse_pypi_spec_valid(spec: str, expected: PypiSpec) -> None:
    assert parse_pypi_spec(spec) == expected


@pytest.mark.parametrize(
    ("spec", "match"),
    [
        ("", "Empty PyPI requirement"),
        ("git+https://github.com/org/repo.git", "Unnamed direct URL or VCS PyPI requirement"),
        ("https://example.com/pkg.whl", "Unnamed direct URL or VCS PyPI requirement"),
        ("pkg>=1.0; python_version < '3.13'", "environment markers"),
        ("pkg[]", "Malformed extras"),
        ("pkg @ ", "Missing URL after '@'"),
        ("pkg @ local/path.whl", "must include a URL scheme"),
        ("pkg>=", "Malformed PyPI version specifier"),
    ],
)
def test_parse_pypi_spec_invalid_raises(spec: str, match: str) -> None:
    with pytest.raises(ValueError, match=match):
        parse_pypi_spec(spec)


@pytest.mark.parametrize(
    ("channel", "expected"),
    [
        ("conda-forge", "conda-forge"),
        ("rapidsai-nightly", "rapidsai-nightly"),
        ("nvidia/label/cuda-12.9.0", "nvidia/label/cuda-12.9.0"),
        ("conda-forge/linux-64", "conda-forge/linux-64"),
        ("https://conda.anaconda.org/conda-forge", "https://conda.anaconda.org/conda-forge"),
        ("file:///tmp/my-channel", "file:///tmp/my-channel"),
    ],
)
def test_normalize_channel_preserves_names_and_urls(channel: str, expected: str) -> None:
    assert normalize_channel(channel) == expected


def test_normalize_channel_converts_local_paths_to_file_uri(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    local_dir = tmp_path / "local-channel"
    local_dir.mkdir()
    nested_dir = tmp_path / "sub" / "channel"
    nested_dir.mkdir(parents=True)
    assert normalize_channel(str(local_dir)) == local_dir.resolve().as_uri()

    monkeypatch.chdir(tmp_path)
    assert normalize_channel("./local-channel") == local_dir.resolve().as_uri()
    assert normalize_channel("sub/channel") == nested_dir.resolve().as_uri()


def test_normalize_channel_empty_raises() -> None:
    with pytest.raises(ValueError, match="Empty channel name"):
        normalize_channel("   ")


@pytest.mark.parametrize(
    ("arch", "expected"),
    [
        ("x86_64", "linux-64"),
        ("aarch64", "linux-aarch64"),
    ],
)
def test_map_arch_to_subdir_supported(arch: str, expected: str) -> None:
    assert map_arch_to_subdir(arch) == expected


def test_map_arch_to_subdir_unsupported_raises() -> None:
    with pytest.raises(ValueError, match=r"Unsupported arch value 'arm64'.*aarch64, x86_64"):
        map_arch_to_subdir("arm64")


def test_infer_glibc_version_from_sysroot() -> None:
    assert infer_glibc_version((CondaSpec(name="sysroot_linux-64", version="==2.28"),)) == "2.28"
    assert infer_glibc_version((CondaSpec(name="sysroot_linux-aarch64", version="=2.17"),)) == "2.17"
    assert infer_glibc_version((CondaSpec(name="cmake", version=">=4.3"),)) is None


def test_infer_glibc_version_scoped_by_subdir() -> None:
    specs = (CondaSpec(name="sysroot_linux-64", version="==2.28"),)
    assert infer_glibc_version(specs, subdir="linux-64") == "2.28"
    assert infer_glibc_version(specs, subdir="linux-aarch64") is None


def test_infer_glibc_version_conflicting_raises() -> None:
    specs = (
        CondaSpec(name="sysroot_linux-64", version="==2.17"),
        CondaSpec(name="sysroot_linux-64", version="==2.28"),
    )
    with pytest.raises(ValueError, match="Conflicting sysroot_linux-\\* glibc versions"):
        infer_glibc_version(specs)


@pytest.mark.parametrize(
    ("file_key", "non_arch_combo", "expected"),
    [
        ("all", (("cuda", "12.9"),), "all-cuda129"),
        ("all", (("cuda", "12.9"), ("py", "3.13")), "all-cuda129-py313"),
        ("all", (("cuda", "12.9"), ("py", None)), "all-cuda129"),
        ("test_cpp", (("cuda", "13.4"),), "test-cpp-cuda134"),
        ("My_Env", (), "my-env"),
    ],
)
def test_sanitize_environment_name(
    file_key: str,
    non_arch_combo: tuple[tuple[str, str | None], ...],
    expected: str,
) -> None:
    assert sanitize_environment_name(file_key, non_arch_combo) == expected


def test_workspace_environment_name_collision_raises(tmp_path: Path) -> None:
    config_path = tmp_path / "dependencies.yaml"
    config_path.write_text(
        dedent(
            """\
            files:
              test_cpp:
                output: pixi
                includes: [a]
              test-cpp:
                output: pixi
                includes: [a]
            channels:
              - conda-forge
            dependencies:
              a:
                common:
                  - output_types: conda
                    packages:
                      - cmake
            """
        )
    )
    with pytest.raises(ValueError, match="Pixi environment name collision: 'test-cpp'"):
        main(["--config", str(config_path)])


def test_workspace_aggregates_file_keys_by_pixi_dir(tmp_path: Path) -> None:
    config_path = tmp_path / "dependencies.yaml"
    config_path.write_text(
        dedent(
            """\
            files:
              dev:
                output: pixi
                matrix:
                  cuda: ["12.9", "13.4"]
                  arch: [x86_64]
                includes: [core, cuda_ver]
              checks:
                output: pixi
                includes: [lint]
              subpkg:
                output: pixi
                pixi_dir: sub
                includes: [lint]
            channels:
              - rapidsai
              - conda-forge
            dependencies:
              core:
                common:
                  - output_types: conda
                    packages:
                      - cmake>=4.3
                  - output_types: requirements
                    packages:
                      - ignored-req-only
              cuda_ver:
                specific:
                  - output_types: conda
                    matrices:
                      - matrix:
                          cuda: "12.9"
                        packages:
                          - cuda-version=12.9
                      - matrix:
                          cuda: "13.4"
                        packages:
                          - cuda-version=13.4
              lint:
                common:
                  - output_types: pixi
                    packages:
                      - pre-commit
            """
        )
    )

    main(["--config", str(config_path)])

    root_doc = tomlkit.loads((tmp_path / "pixi.toml").read_text())
    assert root_doc["workspace"]["requires-pixi"] == ">=0.87.0"
    assert root_doc["workspace"]["channel-priority"] == "strict"
    assert "name" not in root_doc["workspace"]
    assert "conda-pypi-map" not in root_doc["workspace"]
    assert set(root_doc["environments"].keys()) == {"dev-cuda129", "dev-cuda134", "checks"}
    assert root_doc["environments"]["dev-cuda129"]["platforms"] == ["linux-64-cuda129"]
    assert root_doc["environments"]["dev-cuda134"]["platforms"] == ["linux-64-cuda134"]
    assert root_doc["environments"]["checks"]["platforms"] == ["linux-64", "linux-aarch64"]
    assert root_doc["environments"]["dev-cuda129"]["no-default-feature"] is True
    assert root_doc["feature"]["core"]["dependencies"] == {"cmake": ">=4.3"}

    sub_doc = tomlkit.loads((tmp_path / "sub" / "pixi.toml").read_text())
    assert set(sub_doc["environments"].keys()) == {"subpkg"}
    assert sub_doc["feature"]["lint"]["dependencies"] == {"pre-commit": "*"}


def test_workspace_arch_specific_target_conda_and_pypi(tmp_path: Path) -> None:
    config_path = tmp_path / "dependencies.yaml"
    config_path.write_text(
        dedent(
            """\
            files:
              all:
                output: pixi
                matrix:
                  arch: [x86_64, aarch64]
                includes: [tools]
            channels:
              - rapidsai
              - conda-forge
            dependencies:
              tools:
                common:
                  - output_types: conda
                    packages:
                      - ninja
                      - pip:
                          - common-pypkg
                specific:
                  - output_types: conda
                    matrices:
                      - matrix:
                          arch: x86_64
                        packages:
                          - gcc_linux-64=14.*
                          - sysroot_linux-64==2.28
                          - pip:
                              - x86-only-pkg>=1.0
                      - matrix:
                          arch: aarch64
                        packages:
                          - gcc_linux-aarch64=14.*
                          - sysroot_linux-aarch64==2.28
                          - pip:
                              - arm-only-pkg>=1.0
            """
        )
    )

    main(["--config", str(config_path)])

    doc = tomlkit.loads((tmp_path / "pixi.toml").read_text())
    assert doc["workspace"]["platforms"] == [
        {"name": "linux-64-glibc228", "subdir": "linux-64", "glibc": "2.28"},
        {"name": "linux-aarch64-glibc228", "subdir": "linux-aarch64", "glibc": "2.28"},
    ]
    assert doc["workspace"]["conda-pypi-map"] == {"rapidsai": {"same-name-heuristic": True}}
    tools_feature = doc["feature"]["tools"]
    assert tools_feature["dependencies"] == {"ninja": "*"}
    assert tools_feature["pypi-dependencies"] == {"common-pypkg": "*"}
    assert tools_feature["target"]["linux-64"]["dependencies"] == {
        "gcc_linux-64": "14.*",
        "sysroot_linux-64": "==2.28",
    }
    assert tools_feature["target"]["linux-64"]["pypi-dependencies"] == {"x86-only-pkg": ">=1.0"}
    assert tools_feature["target"]["linux-aarch64"]["dependencies"] == {
        "gcc_linux-aarch64": "14.*",
        "sysroot_linux-aarch64": "==2.28",
    }
    assert tools_feature["target"]["linux-aarch64"]["pypi-dependencies"] == {"arm-only-pkg": ">=1.0"}


def test_workspace_platform_disambiguates_mixed_glibc(tmp_path: Path) -> None:
    config_path = tmp_path / "dependencies.yaml"
    config_path.write_text(
        dedent(
            """\
            files:
              build:
                output: pixi
                matrix:
                  cuda: ["13.4"]
                  arch: [x86_64]
                includes: [with_sysroot]
              test:
                output: pixi
                matrix:
                  cuda: ["13.4"]
                  arch: [x86_64]
                includes: [no_sysroot]
            channels:
              - conda-forge
            dependencies:
              with_sysroot:
                common:
                  - output_types: conda
                    packages:
                      - sysroot_linux-64==2.28
              no_sysroot:
                common:
                  - output_types: conda
                    packages:
                      - pytest
            """
        )
    )

    main(["--config", str(config_path)])

    doc = tomlkit.loads((tmp_path / "pixi.toml").read_text())
    assert doc["workspace"]["platforms"] == [
        {"name": "linux-64-cuda134-glibc228", "subdir": "linux-64", "cuda": "13.4", "glibc": "2.28"},
        {"name": "linux-64-cuda134", "subdir": "linux-64", "cuda": "13.4"},
    ]
    assert doc["environments"]["build-cuda134"]["platforms"] == ["linux-64-cuda134-glibc228"]
    assert doc["environments"]["test-cuda134"]["platforms"] == ["linux-64-cuda134"]


def test_workspace_quotes_dotted_feature_names_and_handles_default_file_key(tmp_path: Path) -> None:
    config_path = tmp_path / "dependencies.yaml"
    config_path.write_text(
        dedent(
            """\
            files:
              default:
                output: pixi
                includes: [my.feature]
            channels:
              - conda-forge
            dependencies:
              my.feature:
                common:
                  - output_types: conda
                    packages:
                      - ninja
            """
        )
    )

    main(["--config", str(config_path)])

    raw = (tmp_path / "pixi.toml").read_text()
    assert '[feature."my.feature".dependencies]' in raw
    doc = tomlkit.loads(raw)
    assert doc["environments"]["default"]["features"] == ["my.feature"]


def test_workspace_conda_pypi_map_omitted_when_only_conda_forge(tmp_path: Path) -> None:
    config_path = tmp_path / "dependencies.yaml"
    config_path.write_text(
        dedent(
            """\
            files:
              docs:
                output: pixi
                includes: [docs]
            channels:
              - conda-forge
            dependencies:
              docs:
                common:
                  - output_types: conda
                    packages:
                      - pip:
                          - nvidia-sphinx-theme
            """
        )
    )

    main(["--config", str(config_path)])

    doc = tomlkit.loads((tmp_path / "pixi.toml").read_text())
    assert "conda-pypi-map" not in doc["workspace"]


def test_stdout_mode_flat_dependencies_when_unique(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    config_path = tmp_path / "dependencies.yaml"
    config_path.write_text(
        dedent(
            """\
            files:
              checks:
                output: none
                includes: [a, b]
            channels:
              - rapidsai
              - conda-forge
            dependencies:
              a:
                common:
                  - output_types: conda
                    packages:
                      - pre-commit
                      - python=3.13
              b:
                common:
                  - output_types: conda
                    packages:
                      - python=3.13
                      - pip:
                          - nvidia-sphinx-theme
            """
        )
    )

    main(["--config", str(config_path), "--output", "pixi", "--file-key", "checks", "--matrix", ""])
    doc = tomlkit.loads(capsys.readouterr().out)

    assert doc["workspace"]["platforms"] == ["linux-64", "linux-aarch64"]
    assert doc["workspace"]["conda-pypi-map"] == {"rapidsai": {"same-name-heuristic": True}}
    assert doc["dependencies"] == {"pre-commit": "*", "python": "=3.13"}
    assert doc["pypi-dependencies"] == {"nvidia-sphinx-theme": "*"}
    assert "feature" not in doc
    assert "environments" not in doc


def test_stdout_mode_uses_features_on_duplicate_constraints(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config_path = tmp_path / "dependencies.yaml"
    config_path.write_text(
        dedent(
            """\
            files:
              oldest:
                output: none
                includes: [numpy_run, test_cudf]
            channels:
              - rapidsai-nightly
              - conda-forge
            dependencies:
              numpy_run:
                common:
                  - output_types: conda
                    packages:
                      - numpy>=2.0,<3.0
              test_cudf:
                common:
                  - output_types: conda
                    packages:
                      - numpy==2.0.*
                  - output_types: pixi
                    packages:
                      - pytest>=9
            """
        )
    )

    main(
        [
            "--config",
            str(config_path),
            "--output",
            "pixi",
            "--file-key",
            "oldest",
            "--matrix",
            "cuda=13.4;arch=x86_64",
        ]
    )
    doc = tomlkit.loads(capsys.readouterr().out)

    assert "dependencies" not in doc
    assert doc["feature"]["numpy_run"]["dependencies"] == {"numpy": ">=2.0,<3.0"}
    assert doc["feature"]["test_cudf"]["dependencies"] == {"numpy": "2.0.*", "pytest": ">=9"}
    assert doc["environments"]["default"] == {
        "features": ["numpy_run", "test_cudf"],
        "no-default-feature": True,
    }


def test_stdout_mode_multiple_file_keys_and_prepend_local_channel(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    local_channel = tmp_path / "local-chan"
    local_channel.mkdir()
    config_path = tmp_path / "dependencies.yaml"
    config_path.write_text(
        dedent(
            """\
            files:
              base:
                output: none
                includes: [base_deps]
              compat:
                output: none
                includes: [compat_deps]
            channels:
              - rapidsai
              - conda-forge
            dependencies:
              base_deps:
                common:
                  - output_types: conda
                    packages:
                      - pytest>=9
              compat_deps:
                common:
                  - output_types: conda
                    packages:
                      - polars==2.2.*
                      - pip:
                          - polars-iceberg>=0.1.0
            """
        )
    )

    main(
        [
            "--config",
            str(config_path),
            "--output",
            "pixi",
            "--file-key",
            "base",
            "--file-key",
            "compat",
            "--prepend-channel",
            str(local_channel),
            "--matrix",
            "cuda=13.4;arch=x86_64",
        ]
    )
    raw = capsys.readouterr().out
    doc = tomlkit.loads(raw)
    expected_uri = local_channel.resolve().as_uri()

    assert doc["workspace"]["channels"] == [expected_uri, "rapidsai", "conda-forge"]
    assert doc["workspace"]["conda-pypi-map"] == {
        expected_uri: {"same-name-heuristic": True},
        "rapidsai": {"same-name-heuristic": True},
    }
    assert f'"{expected_uri}" = {{same-name-heuristic = true}}' in raw
    assert doc["dependencies"] == {"polars": "2.2.*", "pytest": ">=9"}
    assert doc["pypi-dependencies"] == {"polars-iceberg": ">=0.1.0"}


def test_stdout_mode_multiple_non_arch_combos_raises(tmp_path: Path) -> None:
    config_path = tmp_path / "dependencies.yaml"
    config_path.write_text(
        dedent(
            """\
            files:
              all:
                output: pixi
                matrix:
                  cuda: ["12.9", "13.4"]
                includes: [a]
            channels:
              - conda-forge
            dependencies:
              a:
                common:
                  - output_types: conda
                    packages:
                      - cmake
            """
        )
    )

    with pytest.raises(ValueError, match="Writing Pixi output to stdout requires a single non-arch matrix combination"):
        make_dependency_files(
            parsed_config=_config.load_config_from_file(config_path),
            file_keys=["all"],
            output={_config.Output.PIXI},
            matrix=None,
            prepend_channels=[],
            to_stdout=True,
        )


def test_output_conda_override_works_on_pixi_file_key(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config_path = tmp_path / "dependencies.yaml"
    config_path.write_text(
        dedent(
            """\
            files:
              all:
                output: [conda, pixi]
                includes: [a]
            channels:
              - conda-forge
            dependencies:
              a:
                common:
                  - output_types: conda
                    packages:
                      - cmake
                  - output_types: pixi
                    packages:
                      - pixi-only
            """
        )
    )

    main(["--config", str(config_path), "--output", "conda", "--file-key", "all", "--matrix", ""])
    out = capsys.readouterr().out
    assert "cmake" in out
    assert "pixi-only" not in out


def test_delete_existing_files_cleans_only_generated_pixi_toml(tmp_path: Path) -> None:
    generated_dir = tmp_path / "generated"
    generated_dir.mkdir()
    generated_file = generated_dir / "pixi.toml"
    generated_file.write_text(f"{HEADER}\n[workspace]\n")

    hand_authored_dir = tmp_path / "manual"
    hand_authored_dir.mkdir()
    hand_authored_file = hand_authored_dir / "pixi.toml"
    hand_authored_file.write_text("[workspace]\nname = 'manual'\n")

    delete_existing_files(str(tmp_path))

    assert not generated_file.exists()
    assert hand_authored_file.exists()


def test_get_filename_and_output_dir_for_pixi(tmp_path: Path) -> None:
    file_config = _config.File(
        output={_config.Output.PIXI},
        includes=["a"],
        pixi_dir=Path("custom/pixi"),
    )
    assert get_filename(_config.Output.PIXI, "all", {"cuda": "13.4"}) == "pixi.toml"
    assert get_output_dir(
        file_type=_config.Output.PIXI,
        config_file_path=tmp_path / "dependencies.yaml",
        file_config=file_config,
    ) == str(tmp_path / "custom" / "pixi")


def test_make_dependency_file_direct_call_for_pixi(tmp_path: Path) -> None:
    contents = make_dependency_file(
        file_type=_config.Output.PIXI,
        conda_env_name=None,
        file_name="pixi.toml",
        config_file=tmp_path / "dependencies.yaml",
        output_dir=tmp_path,
        conda_channels=["conda-forge"],
        dependencies=["cmake>=4.3", {"pip": ["nvidia-sphinx-theme"]}],
        extras=None,
    )
    assert HEADER in contents
    doc = tomlkit.loads(contents)
    assert doc["workspace"]["requires-pixi"] == ">=0.87.0"
    assert doc["dependencies"] == {"cmake": ">=4.3"}
    assert doc["pypi-dependencies"] == {"nvidia-sphinx-theme": "*"}


def test_conda_and_pypi_spec_to_toml_value_complex_forms() -> None:
    conda_with_channel = parse_conda_spec("conda-forge::pkg>=1.0").to_toml_value()
    assert conda_with_channel == {"version": ">=1.0", "channel": "conda-forge"}

    conda_with_build = parse_conda_spec("libxgboost=*=cuda*").to_toml_value()
    assert conda_with_build == {"version": "*", "build": "cuda*"}

    pypi_extras = parse_pypi_spec("tensorflow[and-cuda]").to_toml_value()
    assert pypi_extras == {"version": "*", "extras": ["and-cuda"]}

    pypi_url = parse_pypi_spec("pkg @ https://example.com/pkg-1.0.whl").to_toml_value()
    assert pypi_url == {"url": "https://example.com/pkg-1.0.whl"}

    pypi_git = parse_pypi_spec("pkg[a] @ git+https://github.com/org/repo.git@main#subdirectory=python").to_toml_value()
    assert pypi_git == {
        "git": "https://github.com/org/repo.git",
        "rev": "main",
        "subdirectory": "python",
        "extras": ["a"],
    }


def test_sanitize_environment_name_non_alphanumeric_raises() -> None:
    with pytest.raises(ValueError, match="contains no alphanumeric characters"):
        sanitize_environment_name("___", ())


def test_parse_dependencies_for_include_unsupported_map_raises() -> None:
    with pytest.raises(ValueError, match="Unsupported map dependency"):
        parse_dependencies_for_include("build", [{"if": "unix", "then": "make"}])


def test_workspace_multiple_shared_constraints_plus_target_constraint_do_not_collide(tmp_path: Path) -> None:
    config_path = tmp_path / "dependencies.yaml"
    config_path.write_text(
        dedent(
            """\
            files:
              all:
                output: pixi
                matrix:
                  arch: [x86_64, aarch64]
                includes: [core]
            channels:
              - conda-forge
            dependencies:
              core:
                common:
                  - output_types: conda
                    packages:
                      - foo>=1.0
                  - output_types: pixi
                    packages:
                      - foo<2.0
                specific:
                  - output_types: conda
                    matrices:
                      - matrix:
                          arch: x86_64
                        packages:
                          - foo!=1.5
                      - matrix:
                          arch: aarch64
                        packages: []
            """
        )
    )

    main(["--config", str(config_path)])

    doc = tomlkit.loads((tmp_path / "pixi.toml").read_text())
    assert doc["feature"]["core"]["dependencies"] == {"foo": "<2.0"}
    assert "target" not in doc["feature"]["core"]
    assert doc["feature"]["core-2"]["dependencies"] == {"foo": ">=1.0"}
    assert "target" not in doc["feature"]["core-2"]
    assert "dependencies" not in doc["feature"]["core-3"]
    assert doc["feature"]["core-3"]["target"]["linux-64"]["dependencies"] == {"foo": "!=1.5"}
    assert doc["environments"]["all"]["features"] == ["core", "core-2", "core-3"]


def test_stdout_mode_intra_include_duplicate_constraints_use_overflow_feature(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config_path = tmp_path / "dependencies.yaml"
    config_path.write_text(
        dedent(
            """\
            files:
              all:
                output: none
                includes: [runtime]
            channels:
              - conda-forge
            dependencies:
              runtime:
                common:
                  - output_types: conda
                    packages:
                      - numpy>=2.0,<3.0
                  - output_types: pixi
                    packages:
                      - numpy==2.0.*
            """
        )
    )

    main(["--config", str(config_path), "--output", "pixi", "--file-key", "all", "--matrix", "arch=x86_64"])
    doc = tomlkit.loads(capsys.readouterr().out)

    assert "dependencies" not in doc
    assert doc["feature"]["runtime"]["dependencies"] == {"numpy": "2.0.*"}
    assert doc["feature"]["runtime-2"]["dependencies"] == {"numpy": ">=2.0,<3.0"}
    assert doc["environments"]["default"] == {
        "features": ["runtime", "runtime-2"],
        "no-default-feature": True,
    }


def test_stdout_mode_multiple_file_keys_with_duplicate_constraints_use_features(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config_path = tmp_path / "dependencies.yaml"
    config_path.write_text(
        dedent(
            """\
            files:
              all:
                output: none
                includes: [run_polars]
              compat:
                output: none
                includes: [compat_polars]
            channels:
              - conda-forge
            dependencies:
              run_polars:
                common:
                  - output_types: conda
                    packages:
                      - polars>=2.0,<2.3
              compat_polars:
                common:
                  - output_types: conda
                    packages:
                      - polars==2.2.*
            """
        )
    )

    main(
        [
            "--config",
            str(config_path),
            "--output",
            "pixi",
            "--file-key",
            "all",
            "--file-key",
            "compat",
            "--matrix",
            "arch=x86_64",
        ]
    )
    doc = tomlkit.loads(capsys.readouterr().out)

    assert "dependencies" not in doc
    assert doc["feature"]["run_polars"]["dependencies"] == {"polars": ">=2.0,<2.3"}
    assert doc["feature"]["compat_polars"]["dependencies"] == {"polars": "2.2.*"}
    assert doc["environments"]["default"] == {
        "features": ["run_polars", "compat_polars"],
        "no-default-feature": True,
    }


def test_make_dependency_files_pixi_stdout_with_output_none(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config_path = tmp_path / "dependencies.yaml"
    config_path.write_text(
        dedent(
            """\
            files:
              checks:
                output: pixi
                includes: [lint]
            channels:
              - conda-forge
            dependencies:
              lint:
                common:
                  - output_types: conda
                    packages:
                      - pre-commit
            """
        )
    )

    make_dependency_files(
        parsed_config=_config.load_config_from_file(config_path),
        file_keys=["checks"],
        output=None,
        matrix={"arch": ["x86_64"]},
        prepend_channels=[],
        to_stdout=True,
    )
    doc = tomlkit.loads(capsys.readouterr().out)
    assert doc["workspace"]["platforms"] == ["linux-64"]
    assert doc["dependencies"] == {"pre-commit": "*"}

