"""GitHub tracker: repo stats, issue list, and create/close actions."""

from __future__ import annotations

import streamlit as st

from crawlect import config
from crawlect.clients import GitHub, ProviderError

LABEL_COLORS = {
    "bug": "red",
    "enhancement": "blue",
    "documentation": "orange",
    "question": "violet",
    "research": "green",
    "rag": "green",
}

st.title("GitHub tracker")
st.caption("Track issues for any public repository. Creating and closing issues needs a GITHUB_TOKEN with issue write access.")

if "gh_repo" not in st.session_state:
    st.session_state.gh_repo = None

if st.session_state.gh_repo is None:
    with st.form("connect_repo"):
        owner = st.text_input("Repository owner", placeholder="e.g. octocat")
        repo = st.text_input("Repository name", placeholder="e.g. hello-world")
        if st.form_submit_button("Connect repository", type="primary", disabled=not (owner and repo)):
            st.session_state.gh_repo = (owner.strip(), repo.strip())
            st.rerun()
    st.stop()

owner, repo = st.session_state.gh_repo
client = GitHub()

head_a, head_b, head_c, head_d = st.columns([4, 1, 1, 1])
head_a.subheader(f"{owner}/{repo}")
if head_b.button("Refresh", icon=":material/refresh:"):
    st.rerun()
if head_c.button("Change repo"):
    st.session_state.gh_repo = None
    st.rerun()

try:
    stats = client.repo_stats(owner, repo)
except ProviderError as exc:
    st.error(str(exc))
    st.stop()

if stats.get("description"):
    st.caption(stats["description"])
if stats.get("html_url"):
    st.markdown(f"[Open on GitHub]({stats['html_url']})")

m = st.columns(4)
m[0].metric("Open issues", stats.get("open_issues", 0))
m[1].metric("Closed issues", stats.get("closed_issues", 0))
m[2].metric("Stars", stats.get("stars", 0))
m[3].metric("Forks", stats.get("forks", 0))

if head_d.button("New issue", icon=":material/add:", type="primary"):
    st.session_state.gh_new_issue = True

if st.session_state.get("gh_new_issue"):
    with st.form("new_issue", clear_on_submit=True):
        title = st.text_input("Title")
        body = st.text_area("Description", height=120)
        labels = st.text_input("Labels (comma-separated)", placeholder="bug, rag, enhancement")
        submitted = st.form_submit_button("Create issue", disabled=not title)
        if submitted:
            try:
                issue = client.create_issue(
                    owner,
                    repo,
                    title,
                    body,
                    [label.strip() for label in labels.split(",") if label.strip()],
                )
                st.success(f"Created #{issue.get('number')}")
                st.session_state.gh_new_issue = False
            except ProviderError as exc:
                st.error(str(exc))

state_filter = st.segmented_control("Show", ["open", "closed", "all"], default="open", key="gh_state") or "open"
try:
    issues = [i for i in client.list_issues(owner, repo, state=state_filter) if "pull_request" not in i]
except ProviderError as exc:
    st.error(str(exc))
    issues = []

if not issues:
    st.info(f"No {state_filter} issues.")
for issue in issues:
    with st.container(border=True):
        a, b = st.columns([5, 1])
        icon = ":material/radio_button_checked:" if issue.get("state") == "open" else ":material/check_circle:"
        a.markdown(f"{icon} [{issue.get('title')}]({issue.get('html_url')}) `#{issue.get('number')}`")
        label_text = " ".join(
            f":{LABEL_COLORS.get(lbl.get('name'), 'gray')}-badge[{lbl.get('name')}]" for lbl in (issue.get("labels") or [])
        )
        meta = f"by {(issue.get('user') or {}).get('login', 'unknown')}"
        if issue.get("comments"):
            meta += f" · {issue['comments']} comments"
        a.markdown(f"{label_text}  \n{meta}")
        if issue.get("state") == "open":
            if b.button("Close", key=f"close_{issue['number']}", use_container_width=True):
                try:
                    client.close_issue(owner, repo, issue["number"])
                    st.rerun()
                except ProviderError as exc:
                    st.error(str(exc))

if not config.github_token():
    st.caption("No GITHUB_TOKEN set: reads work for public repos, but creating and closing issues will fail.")
