from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from reverse_agent.platform_v1.functional_validation import repository_base
from reverse_agent.platform_v1.repository_workspace import RepositoryWorkspaceBinding
from reverse_agent.platform_v1.task_service import TaskStoreError


def test_repository_base_returns_empty_for_non_git_directory(tmp_path: Path) -> None:
    binding = RepositoryWorkspaceBinding(
        repository="local/Projects-7a7e1d67808e",
        repo_dir=tmp_path,
        mode="directory",
    )
    with patch("reverse_agent.platform_v1.functional_validation.resolve_repository_workspace", return_value=binding), \
         patch("reverse_agent.platform_v1.functional_validation.is_offline_app", return_value=False), \
         patch("reverse_agent.platform_v1.functional_validation.git_output") as mock_git:
        assert repository_base("local/Projects-7a7e1d67808e") == ""
        mock_git.assert_not_called()


def test_repository_base_still_raises_for_broken_git_local_repo(tmp_path: Path) -> None:
    binding = RepositoryWorkspaceBinding(
        repository="local/Broken-1234567890ab",
        repo_dir=tmp_path,
        mode="local",
    )
    with patch("reverse_agent.platform_v1.functional_validation.resolve_repository_workspace", return_value=binding), \
         patch("reverse_agent.platform_v1.functional_validation.is_offline_app", return_value=False), \
         patch("reverse_agent.platform_v1.functional_validation.git_output",
               side_effect=TaskStoreError("functional_git_observation_failed")):
        with pytest.raises(TaskStoreError, match="functional_git_observation_failed"):
            repository_base("local/Broken-1234567890ab")
