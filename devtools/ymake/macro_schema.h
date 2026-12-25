#pragma once

class TBuildConfiguration;

// Write formal signatures and resolved module aliases to conf.Cmsg().
// Output creation and write errors propagate to the caller.
// The versioned JSON contract is documented in macro_schema.md.
void DumpMacroSchema(const TBuildConfiguration& conf);
