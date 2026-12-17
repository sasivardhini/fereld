# Fereld interface direction

This is a proposed design baseline for maintainer review.

Fereld is a tool for operating machines and applications. It should resemble an operator's workbench, not an investor dashboard.

- Default to workers and recent jobs. Group applications, resources and access separately.
- Use warm neutral surfaces, restrained blue links and ordinary system type. Use monospace for commands, paths and identifiers, not ordinary reading text.
- Use red and amber for actual failure or attention; green only for verified success. A registered resource is not necessarily healthy. Never synthesize a latency, certificate status, graph or activity count.
- Hide protected data before authentication. Distinguish empty, loading, unavailable and stale data. Show the source or scope of a number and the last successful update.
- Use native tables for records and actionable messages for empty states. Controls must perform their labeled operation, including error handling.
- Keep the CLI and existing APIs available. Don't invent new dashboard capabilities just to fill a layout.
- Support keyboard focus, readable text and small screens; table overflow should be local to the table.
- Screenshots must come from the real product. Mark older captures and experimental features.

Review actual rendered pages on desktop and mobile before treating this direction as shipped.
