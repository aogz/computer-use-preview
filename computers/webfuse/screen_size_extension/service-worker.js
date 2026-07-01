// Registers a custom MCP automation tool that reports the current Webfuse
// session screen size. Any MCP client connected to the Session MCP Server will
// list `get_screen_size` and can call it to learn the real, dynamic viewport
// (the WebfuseComputer provider calls it right after connecting).
//
// Registered in the service worker so it outlives page navigations. The tool is
// also declared statically in manifest.json so the MCP server lists it before
// any page has loaded.
browser.webfuseSession.registerTool({
    name: "get_screen_size",
    description:
        'Return the current Webfuse session screen size as JSON: {"width": <px>, "height": <px>}.',
    inputSchema: {
        type: "object",
        properties: {},
    },
    annotations: { readOnlyHint: true },
    execute: async () => {
        const size = await browser.webfuseSession.getScreenSize();
        return JSON.stringify({ width: size.width, height: size.height });
    },
});
