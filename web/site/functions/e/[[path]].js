// Report files are only reachable through a reader's link, so every open is counted.
export const onRequest = () => new Response("Not found", {status: 404});
