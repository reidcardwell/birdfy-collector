# Third-party notices

## adkulik/ha-birdfy

`src/birdfy_collector/api.py` is written from the client in
[adkulik/ha-birdfy](https://github.com/adkulik/ha-birdfy), used under its MIT license.

What was taken: the Birdfy login call and its headers, the chained HMAC-SHA256
`x-nvs-signature` request signing and the `x-nvs-*` headers, the `nvts.co` to `netvue.co`
host fallback, the shapes of the device, event and download-link replies, and the AWS IoT
shadow status read (short-lived keys from `/v1/sts/client`, then a Signature V4 request).
Live view, video and VicoHome were left out.

```
MIT License

Copyright (c) 2026 Adam Kulik

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```
