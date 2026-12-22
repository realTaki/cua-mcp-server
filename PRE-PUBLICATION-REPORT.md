# CUA MCP Server: Pre-publication note

CUA MCP Server connects clients such as Claude and the Gemini app to authorized CUA Spaces for terminal, file, and desktop work. Other remote MCP clients can use the same endpoint if they support its transport and authentication. It keeps frequently used tools directly discoverable and provides a search interface for the rest. A companion service transfers files over HTTPS using per-operation, expiring links; the client does not have to pass the file contents through a model.

The reference design assumes a Linux gateway host, systemd user services, private connectivity to the Spaces hosts, and an OAuth front door for remote MCP access. The examples in the English README use placeholders. A deployer must bring their own ingress, authorization policy, credentials, and state storage.

The English documentation covers the design, deployment assumptions, operator commands, and interface contracts. Before publishing the repository, prepare a separate release candidate with example configuration and review its tracked files, history, and release materials for private deployment information. This note is not a security audit, and it does not establish that the current repository or a live deployment is ready for public release.
