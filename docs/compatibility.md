# Compatibility policy

The configuration and result contracts will be frozen with the release of version `1.0.0`.
Until then:

- configuration may change without a migration command;
- native result producers must pin the same exact runtime commit as generated workflows;
- generated output may change between commits;
- mutable Action refs and broad version ranges are unsupported.

Generated artifacts are compiler-owned. Prettier 3.6.2 compatibility is provided through the
managed `.prettierignore` block, and generated YAML follows standard yamllint sequence
indentation. The JSON representation is deterministic, sorted, two-space-indented compiler output;
formatters must consume the generated-file list or the managed ignore block instead of rewriting
it.

The CLI, provider, generated workflows, and Action runtime must use one compatible release set.
Providers declare an exact core dependency, and generated workflows pin the Action runtime by
commit. During an unreleased source installation, update the workspace checkout and
`provider.configuration.runtime.action` together; mixing compiler generations intentionally fails
artifact provenance validation.

The stable release will assign explicit graph and result versions, document supported reading
windows, and define migrations before publication. Existing version numbers will not be
silently reinterpreted after that freeze.

When upgrading from 0.2.21, update publishers and pinned runtimes together with the compiler
before regenerating. Execution-only jobs can now fail on configured warning or notice
findings even when the command succeeds. A failed command still fails. Child profiles no
longer implicitly restore `contents: read` denied by the parent. Request it explicitly
when checkout needs it. File and finding approvals apply only to checks that permit them.
Result readers must accept up to 20,001 controls (one finding and one file control per
finding plus a node control); upgrade readers before publishing larger artifacts.

Python 3.12 is the oldest supported interpreter. Development and package smoke checks cover
Python 3.12 through 3.14.
