"""Refresh live repository alerts without using push activity as a filter."""

import logging
from typing import Any

import neo4j

import cartography.intel.github.dependabot_alerts as upstream
from cartography.client.core.tx import read_list_of_dicts_tx, run_write_query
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


def _link_preserved_alerts_to_advisories(
    neo4j_session: neo4j.Session,
    repo_urls: set[str],
    loaded_advisory_ids: set[str],
    update_tag: int,
    org_url: str,
) -> None:
    """Link preserved alerts loaded before advisories existed, so the CVE migration cannot orphan them."""
    if not repo_urls:
        return
    rows = neo4j_session.execute_read(
        read_list_of_dicts_tx,
        """
        UNWIND $repo_urls AS repo_url
        MATCH (:GitHubRepository {id: repo_url})<-[:FOUND_IN]-(alert:GitHubDependabotAlert)
        WHERE alert.advisory_ghsa_id IS NOT NULL
          AND NOT (alert)-[:HAS_VULNERABILITY]->(:GitHubSecurityAdvisory)
        RETURN alert.id AS alert_id,
               'GHSA|' + $org_url + '|' + alert.advisory_ghsa_id AS id,
               alert {
                   .advisory_ghsa_id, .cve_id, .has_cve, .advisory_summary,
                   .advisory_description, .advisory_published_at,
                   .advisory_updated_at, .advisory_withdrawn_at, .severity,
                   .cvss_score, .cvss_vector_string, .cvss_v3_score,
                   .cvss_v3_vector_string, .cvss_v4_score, .cvss_v4_vector_string,
                   .epss_percentage, .epss_percentile, .cwe_ids, .identifiers,
                   .references
               } AS advisory
        """,
        repo_urls=sorted(repo_urls),
        org_url=org_url,
    )
    if not rows:
        return
    # Advisories absent from this fetch are rebuilt from the alert's copy of the data.
    missing: dict[str, dict[str, Any]] = {}
    for row in rows:
        if row["id"] not in loaded_advisory_ids:
            missing.setdefault(row["id"], {"id": row["id"], **row["advisory"]})
    upstream.load_advisories(neo4j_session, list(missing.values()), update_tag, org_url)
    run_write_query(
        neo4j_session,
        """
        UNWIND $links AS link
        MATCH (alert:GitHubDependabotAlert {id: link.alert_id})
        MATCH (advisory:GitHubSecurityAdvisory {id: link.advisory_id})
        MERGE (alert)-[rel:HAS_VULNERABILITY]->(advisory)
        ON CREATE SET rel.firstseen = timestamp()
        SET rel.lastupdated = $update_tag
        """,
        links=[{"alert_id": row["alert_id"], "advisory_id": row["id"]} for row in rows],
        update_tag=update_tag,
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
    _link_preserved_alerts_to_advisories(
        neo4j_session,
        excluded_repo_urls or set(),
        {advisory["id"] for advisory in advisories},
        update_tag,
        org_url,
    )
    _touch_preserved_advisories(
        neo4j_session, excluded_repo_urls or set(), update_tag, org_url
    )
    upstream.cleanup(neo4j_session, common_job_parameters, org_url)
    upstream.migrate_legacy_cve_labels(neo4j_session, common_job_parameters, org_url)
