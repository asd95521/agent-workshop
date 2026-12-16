# Roadmap

[Documentation](README.md) · [Changelog](../CHANGELOG.md)

These are ideas for future versions. None has a release date.

## Explain missed recommendations

Studio shows the first rule match and the final decision. When those differ, it can still be hard to tell why. A useful next step would be to show whether a file pattern matched, two reviewers tied or the user only mentioned a term. This should work without storing the user's message or turning on automatic activation.

## Try the example in Studio

The [command-line example](../examples/README.md) runs in a temporary directory. We'd like to offer the same option in Studio so people can inspect the sample roles and undo a correction without adding reviewers to a real project.

## English interface

The setup guide is available in English. Studio's controls, routing history and confirmation dialogs still need an English translation.

## Move an installation

Generated plugins currently contain absolute paths. Moving them to another machine requires a rebuild. We'd like to make that easier and check how upgrades and removal affect custom roles and shortcuts. The package name also needs to be settled before any registry release.
