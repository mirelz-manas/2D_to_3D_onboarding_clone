// CloudFront Function (viewer request) on the website behaviour only, not /api/*.
// App routes such as /asset/rings--2_markers are not files in the bucket: serve index.html
// for any path without a file extension, so opening or reloading them loads the app.
function handler(event) {
  var request = event.request;
  var last = request.uri.split('/').pop();
  if (last.indexOf('.') === -1) {
    request.uri = '/index.html';
  }
  return request;
}
