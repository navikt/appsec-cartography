"""Refresh live repository alerts without using push activity as a filter."""

import logging
from typing import Any

import neo4j

import cartography.intel.github.dependabot_alerts as upstream
from cartography.client.core.tx import run_write_query
from cartography.intel.github.util import github_org_url
from cartography.models.github.dependabot_alerts import GitHubDependabotAlertSchema
from cartography_github.incremental import touch_skipped_repo_resources

logger = logging.getLogger(__name__)


def _touch_preserved_advisories(
    neo4j_session: neo4j.Session,
    repo_urls: set[str],
    update_tag: int,
    org_url: str,
) -> None:
    """Keep advisories that only preserved alerts still link to through cleanup."""
    if not repo_urls:
        return
    run_write_query(
        neo4j_session,
        """
        UNWIND $repo_urls AS repo_url
        MATCH (:GitHubRepository {id: repo_url})<-[:FOUND_IN]-(:GitHubDependabotAlert)
              -[:HAS_VULNERABILITY]->(advisory:GitHubSecurityAdvisory)
        WITH DISTINCT advisory
        MATCH (:GitHubOrganization {id: $org_url})-[rel:RESOURCE]->(advisory)
        SET advisory.lastupdated = $update_tag, rel.lastupdated = $update_tag
        """,
        repo_urls=sorted(repo_urls),
        update_tag=update_tag,
        org_url=org_url,
    )


def sync(
    neo4j_session: neo4j.Session,
    common_job_parameters: dict[str, Any],
    github_api_key: str,
    github_url: str,
    organization: str,
    *,
    excluded_repo_urls: set[str] | None = None,
) -> None:
    org_url = github_org_url(github_url, organization)
    update_tag = common_job_parameters["UPDATE_TAG"]
    fetch_result = upstream.get(github_api_key, github_url, organization)
    if not fetch_result.cleanup_safe:
        logger.warning(
            "Skipping Dependabot alert loading and cleanup for %s because collection was incomplete.",
            organization,
        )
        return

    alerts = fetch_result.alerts
    if excluded_repo_urls is not None:
        alerts = []
        for alert in fetch_result.alerts:
            repo = alert.get("repository") or {}
            if (
                repo.get("html_url") in excluded_repo_urls
                or repo.get("archived")
                or repo.get("disabled")
            ):
                continue
            alerts.append(alert)
    transformed = upstream.transform(alerts, org_url)
    # Advisories are org-scoped, so load them for every fetched alert, excluded or not.
    advisories = (
        transformed["advisories"]
        if alerts is fetch_result.alerts
        else upstream.transform(fetch_result.alerts, org_url)["advisories"]
    )
    upstream.load_users(neo4j_session, transformed["users"], update_tag)
    # Alerts link to their advisory on load, so it must exist first.
    upstream.load_advisories(neo4j_session, advisories, update_tag, org_url)
    upstream.load_alerts(neo4j_session, transformed["alerts"], update_tag, org_url)
    touch_skipped_repo_resources(
        neo4j_session,
        excluded_repo_urls or set(),
        GitHubDependabotAlertSchema(),
        update_tag,
        org_url,
    )
    _touch_preserved_advisories(
        neo4j_session, excluded_repo_urls or set(), update_tag, org_url
    )
    upstream.cleanup(neo4j_session, common_job_parameters, org_url)
    upstream.migrate_legacy_cve_labels(neo4j_session, common_job_parameters, org_url)
