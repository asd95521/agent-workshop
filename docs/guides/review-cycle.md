# Record and undo a correction

[Installation](../getting-started/README.md) · [Example definitions](../../examples/README.md)

The release notes say “The API will go away soon.” Add a rule asking the reviewer to flag any removal that has no date.

## Create a project reviewer

Run these commands in an empty practice directory with the CLI environment active. If you just completed the English setup guide, use that directory and skip to the next section.

```sh
agent-workshop role create release-editor --from-template doc-auditor --activation-mode suggest --activation-keyword "release notes"
agent-workshop role load release-editor
```

The `doc-auditor` template covers documentation in general. Compare its `ROLE.md` with the example [release editor](../../examples/roles/release-editor/ROLE.md).

![Release editor settings and keywords in Studio](../../assets/screenshots/release-editor.png)

## Check when the reviewer is suggested

```sh
agent-workshop role route --client cli --session sample --query "Move the release notes link" --tag route:mention --json
agent-workshop role route --client cli --session sample --query "Review the release notes" --tag route:role:release-editor --json
```

Both requests contain “release notes.” Moving a link is a layout change, so the first call returns `mention`. The second returns `recommend` for `release-editor`. Neither call activates the role. Here you provide the tags yourself. In a conversation the current assistant chooses the tag.

## Add the date check

```sh
agent-workshop role learn release-editor --trigger "A release note announces a removal." --rule "Cite the migration deadline or flag the missing date." --reason "Readers need to plan their upgrade."
agent-workshop role recall release-editor --json
```

Find the new rule in `entries` and note its `lesson_id`. A core rule is loaded up to the role's configured limit. If a rule only applies to migrations, add `--tier topic --tag migrations` when you record it and request the tag on recall.

## Undo the correction

The first rule in a fresh role normally has ID `L001`. Substitute the ID from the previous step. Don't undo another entry.

```sh
agent-workshop role undo release-editor L001
agent-workshop role recall release-editor --json
```

The rule should be gone. The next ID may still advance. For a rule that needs discussion, you can submit a draft in Studio and review it before saving.

## Add the API reviewer

```sh
agent-workshop role create api-reviewer --from-template code-reviewer
agent-workshop team create release-panel --kind panel --members api-reviewer,release-editor
agent-workshop team load release-panel --json
```

This creates the panel and lists its members. [Running a panel](../reference/operations.md#teams) starts workers and requires a configured backend.
