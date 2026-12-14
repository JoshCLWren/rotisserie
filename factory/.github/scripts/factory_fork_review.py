"""Strict paged readers for the contributor fork review context.

Fork review is a read-only snapshot, but it is still authorization-adjacent:
partial thread context must never look like a complete review. Every page goes
through :mod:`factory_review_exclusion`'s one strict GraphQL validator.
"""

from __future__ import annotations

from collections.abc import Callable

from factory_review_exclusion import paged_graphql_records, strict_graphql_connection

FetchPage = Callable[[str | None], object]

THREADS_QUERY = """query($owner:String!,$name:String!,$number:Int!,$after:String){repository(owner:$owner,name:$name){
  pullRequest(number:$number){reviewThreads(first:100,after:$after){
    nodes{id isResolved isOutdated path line
      firstComment:comments(first:1){nodes{body author{login}}}
      comments(first:100){pageInfo{hasNextPage endCursor} nodes{body author{login}}}}
    pageInfo{hasNextPage endCursor}}}}}"""


def review_threads(fetch_page: FetchPage) -> list[dict[str, object]]:
    """Every review thread, or raise: never a partial listing."""
    threads = paged_graphql_records(fetch_page, "fork review threads")
    for thread in threads:
        comments_nodes, comments_has_next, _ = strict_graphql_connection(
            thread.get("comments"), "fork review thread comments"
        )
        if comments_has_next:
            raise ValueError("incomplete review thread comment pagination")
        thread["comments"] = {"nodes": comments_nodes}
    return threads
