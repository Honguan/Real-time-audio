# Third-party notices

Realtime Audio Translator is licensed under the MIT License. See `LICENSE`.

## Python components

The application archive contains Python libraries and PyInstaller output. Exact
versions, upstream sources, and licenses are recorded in `SBOM.cdx.json`.
`THIRD_PARTY_LICENSES.txt` contains the license files available in the exact
packages used by the release build, including notices for native libraries
bundled inside wheels (for example OpenBLAS, LAPACK, and the GCC runtime in
NumPy). Those native files are tracked as part of their exact Python
distribution in the SBOM.

PyAV and hf-xet are locked because faster-whisper and huggingface-hub depend on
them, but the application archive does not contain them or the FFmpeg, x264, and
x265 libraries bundled inside the PyAV wheel.

The CTranslate2 wheel does not contain its license file, so its upstream MIT
notice is reproduced here:

> Copyright (c) 2018- SYSTRAN. Copyright (c) 2019- The OpenNMT Authors.
>
> Permission is hereby granted, free of charge, to any person obtaining a copy
> of this software and associated documentation files (the "Software"), to deal
> in the Software without restriction, including without limitation the rights
> to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
> copies of the Software, and to permit persons to whom the Software is
> furnished to do so, subject to the following conditions:
>
> The above copyright notice and this permission notice shall be included in all
> copies or substantial portions of the Software.
>
> THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
> IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
> FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
> AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
> LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
> OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
> SOFTWARE.

The sentencepiece 0.2.2 and tokenizers 0.23.3 wheels do not contain license
files. Both are licensed under the Apache License 2.0
(https://www.apache.org/licenses/LICENSE-2.0), whose full text is reproduced in
`THIRD_PARTY_LICENSES.txt` under requests. Their package metadata names these
authors:

- sentencepiece (https://github.com/google/sentencepiece): Taku Kudo
- tokenizers (https://github.com/huggingface/tokenizers): Nicolas Patry, Anthony Moi

## Speech detection model

faster-whisper bundles the Silero VAD model (`silero_vad_v6.onnx`) from
https://github.com/snakers4/silero-vad, which is licensed under the MIT License:

> Copyright (c) 2020-present Silero Team
>
> Permission is hereby granted, free of charge, to any person obtaining a copy
> of this software and associated documentation files (the "Software"), to deal
> in the Software without restriction, including without limitation the rights
> to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
> copies of the Software, and to permit persons to whom the Software is
> furnished to do so, subject to the following conditions:
>
> The above copyright notice and this permission notice shall be included in all
> copies or substantial portions of the Software.
>
> THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
> IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
> FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
> AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
> LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
> OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
> SOFTWARE.

The Windows setup executable is built with Inno Setup 7.1.0 under the
[Inno Setup License](https://github.com/jrsoftware/issrc/blob/is-7_1_0/LICENSE.txt).
The compiler version, source, and download hash are locked in
`release-lock.json`.

## Offline translation models

Official releases do not redistribute Argos model packages. The Chinese and
English packages only state a license for their original OPUS model, while the
Japanese and Korean packages do not state a model license. This is not enough
to establish redistribution terms for each complete `.argosmodel` artifact.
Users obtain models directly from Argos through the application and remain
subject to the publisher's terms.

## External speech runtime

Official releases do not redistribute Faster-Whisper-XXL, CUDA, cuBLAS, or
cuDNN files. The Faster-Whisper-XXL repository does not publish a repository
license, and NVIDIA permits redistribution only under its applicable SDK terms.
Users obtain these components directly from their publishers and remain subject
to the publishers' terms. When selected, the Windows installer downloads the
locked archives from the publisher URLs below and verifies their SHA-256; the
archives are not hosted inside this project's release assets:

- Faster-Whisper-XXL: https://github.com/Purfview/whisper-standalone-win/releases
- NVIDIA SDK license: https://docs.nvidia.com/cuda/eula/index.html
- NVIDIA cuDNN license: https://docs.nvidia.com/deeplearning/cudnn/backend/latest/reference/eula.html

This notice is an inventory and attribution record, not legal advice.
