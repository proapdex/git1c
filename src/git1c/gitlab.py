"""Клиент REST API GitLab (v4): группы, проекты, ветки, теги.

Используется для проверки и создания группы и проектов базы, подтверждения публикации и
снимков базы (ADR 0004). Токен передаётся заголовком ``PRIVATE-TOKEN``; проверка TLS не
отключается, собственный CA задаётся файлом.
"""

from __future__ import annotations

import logging
import re
from urllib.parse import quote

import httpx

from .model import Git1cError

log = logging.getLogger(__name__)


def project_name(name: str | None, path: str) -> str:
    """Название проекта по правилам GitLab: буквы, цифры, «_», «.», «+», «-» и пробелы,
    первый символ — буква, цифра или «_». Остальные символы (запятые, скобки, кавычки)
    заменяются пробелом; если ничего не осталось — путь проекта."""
    cleaned = re.sub(r"[^\w.+\- ]", " ", name or "")
    cleaned = re.sub(r"\s+", " ", cleaned).strip().lstrip(".+- ")
    return cleaned[:255] or path


class GitlabError(Git1cError):
    """Ошибка обращения к GitLab. ``retryable`` — имеет ли смысл повтор без изменения настроек."""

    def __init__(self, message: str, *, status: int | None = None, retryable: bool = True):
        super().__init__(message)
        self.status = status
        self.retryable = retryable


def _enc(path: str) -> str:
    return quote(path.strip("/"), safe="")


class GitlabClient:
    def __init__(
        self,
        url: str,
        token: str,
        *,
        ca_file: str | None = None,
        timeout: float = 30.0,
        transport: httpx.BaseTransport | None = None,
    ):
        self.url = url.rstrip("/")
        self._http = httpx.Client(
            base_url=f"{self.url}/api/v4",
            headers={"PRIVATE-TOKEN": token},
            verify=ca_file or True,
            timeout=timeout,
            transport=transport,
        )

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> GitlabClient:
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def _request(self, method: str, path: str, *, ok404: bool = False, **kwargs):
        try:
            r = self._http.request(method, path, **kwargs)
        except httpx.HTTPError as e:
            raise GitlabError(f"GitLab {self.url} недоступен: {type(e).__name__}: {e}") from e
        if ok404 and r.status_code == 404:
            return None
        if r.is_redirect:
            # Старый путь переименованного или удаляемого проекта (группы): GitLab перенаправляет
            # на новый. Для поиска по пути это «по этому пути ничего нет» — путь можно занять.
            if ok404:
                return None
            raise GitlabError(
                f"GitLab: {method} {path} — перенаправление {r.status_code}", status=r.status_code
            )
        if r.status_code >= 400:
            raise self._error(method, path, r)
        return r.json() if r.content else None

    def _error(self, method: str, path: str, r: httpx.Response) -> GitlabError:
        try:
            detail = r.json().get("message") or r.json().get("error") or r.text
        except ValueError:
            detail = r.text
        detail = str(detail)[:500]
        if r.status_code in (401, 403):
            return GitlabError(
                f"GitLab отказал в доступе ({r.status_code}) к {path}: проверьте токен и его права. {detail}",
                status=r.status_code,
                retryable=False,
            )
        retryable = r.status_code >= 500 or r.status_code == 429
        return GitlabError(
            f"GitLab: {method} {path} — {r.status_code}: {detail}", status=r.status_code, retryable=retryable
        )

    # --- группы и проекты ---

    def group(self, path: str) -> dict | None:
        return self._request("GET", f"/groups/{_enc(path)}", ok404=True)

    def project(self, path: str) -> dict | None:
        return self._request("GET", f"/projects/{_enc(path)}", ok404=True)

    def ensure_group(self, path: str) -> dict:
        """Группа по полному пути; недостающие подгруппы создаются (закрытыми)."""
        group = self.group(path)
        if group is not None:
            return group
        parent_path, _, name = path.strip("/").rpartition("/")
        if not parent_path:
            raise GitlabError(
                f"группа {path} не найдена: группу верхнего уровня создайте в GitLab вручную",
                status=404,
                retryable=False,
            )
        parent = self.ensure_group(parent_path)
        log.info("GitLab: создаю группу %s", path)
        return self._request(
            "POST",
            "/groups",
            json={"name": name, "path": name, "parent_id": parent["id"], "visibility": "private"},
        )

    def ensure_project(
        self, group_path: str, project_path: str, *, name: str | None = None
    ) -> tuple[dict, bool]:
        """Проект ``<группа>/<путь>``; если его нет — создаётся пустым и закрытым.

        Возвращает ``(проект, создан)``. Вложенный путь проекта (``sub/proj``) создаёт подгруппы.
        """
        full = f"{group_path.strip('/')}/{project_path.strip('/')}"
        project = self.project(full)
        if project is not None:
            if project.get("marked_for_deletion_at") or project.get("marked_for_deletion_on"):
                raise GitlabError(
                    f"проект GitLab {full} помечен на удаление: восстановите его или удалите окончательно, "
                    "затем повторите перенос",
                    status=409,
                    retryable=False,
                )
            return project, False
        namespace_path, _, path = full.rpartition("/")
        namespace = self.ensure_group(namespace_path)
        log.info("GitLab: создаю проект %s", full)
        project = self._request(
            "POST",
            "/projects",
            json={
                "name": project_name(name, path),
                "path": path,
                "namespace_id": namespace["id"],
                "visibility": "private",
                "initialize_with_readme": False,
            },
        )
        return project, True

    # --- ветки и теги ---

    def branch_commit(self, project: int, branch: str) -> dict | None:
        """Последний коммит ветки (сообщение, автор, дата); None — ветки нет."""
        return self._request("GET", f"/projects/{project}/repository/commits/{_enc(branch)}", ok404=True)

    def branch_head(self, project: str | int, branch: str) -> str | None:
        ref = _enc(str(project)) if isinstance(project, str) else project
        data = self._request("GET", f"/projects/{ref}/repository/branches/{_enc(branch)}", ok404=True)
        return data["commit"]["id"] if data else None

    def tags(self, project: int, *, prefix: str = "", limit: int = 20) -> list[dict]:
        """Теги проекта, самые новые первыми (``prefix`` — начало имени)."""
        params = {"order_by": "updated", "sort": "desc", "per_page": limit}
        if prefix:
            params["search"] = f"^{prefix}"
        return self._request("GET", f"/projects/{project}/repository/tags", params=params) or []

    def create_tag(self, project: int, name: str, ref: str, message: str) -> dict:
        """Аннотированный тег (с сообщением) на коммит ``ref``."""
        return self._request(
            "POST",
            f"/projects/{project}/repository/tags",
            json={"tag_name": name, "ref": ref, "message": message},
        )

    def commit_files(self, project: int, branch: str, message: str, files: dict[str, str]) -> dict:
        """Коммит новых файлов в ветку (в пустом проекте ветка создаётся)."""
        actions = [{"action": "create", "file_path": path, "content": text} for path, text in files.items()]
        return self._request(
            "POST",
            f"/projects/{project}/repository/commits",
            json={"branch": branch, "commit_message": message, "actions": actions},
        )

    def allow_job_token(self, project: int, source_project: int) -> bool:
        """Разрешает токену задания ``source_project`` доступ к ``project``. ``True`` — добавлено."""
        allowed = self._request(
            "GET", f"/projects/{project}/job_token_scope/allowlist", params={"per_page": 100}
        )
        if any(p.get("id") == source_project for p in allowed or []):
            return False
        self._request(
            "POST",
            f"/projects/{project}/job_token_scope/allowlist",
            json={"target_project_id": source_project},
        )
        return True
