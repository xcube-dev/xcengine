## Changes in 0.1.5 (in development)

* Add a link to the HEATWISE project in the documentation (#123)
* Make environment analysis more robust (#126)
* Make sure that necessary libraries are always included in generated
  images (#128)
* Support inverted boolean parameters (#130)
* Allow use of "product" as a parameter name (#131)

## Changes in 0.1.4

* Improve dynamic example notebook (#115)
* Use a default Docker base image without CUDA (#111)
* Make Docker base image configurable (#112)
* Deduplicate repeated entries in generated environment files (#113)
* When building an image, generate an environment file with all dependencies
  and exact versions and build numbers (#114)

## Changes in 0.1.3

* Allow HTTP URLs and other fsspec-supported specifiers as notebook and
  environment file paths (#42)
* Add `s:version` metadata field to CWL as a synonym for
  `s:softwareVersion` (#90)
* Allow creation of EOAP-only and xcube-server-only images, omitting
  unnecessary dependencies (#56)
* Add support for notebook-assisted stage-in (#23, #91, #95)
* Make stage-out catalogue geometry field GeoJSON-compliant (#101
* Support inclusion of local build-time and/or runtime dependencies during
  Docker image build (#98)
* Support staging out of pandas `DataFrame` objects as CSV files (#100)
* Update dynamic example notebook to not require xcube (#107)
* Stage-out: set STAC geometry and bounding box from bounding box limits
  in `attrs` dictionary (#104)

## Changes in 0.1.2

* Improve handling of environment file specification (#63)
* Stop running container on SIGINT (#62)
* `xcetool image run --server` prints server and viewer URLs (#46)
* Improve documentation (#54, #55)
* Improve type annotations and checks (#68)
* Include Dockerfile in built images (#55)
* Look for environment.yml automatically (#41)
* Allow `xcengine image run` to pass arguments to the container (#57, #77)
* Add option for `xcengine image run` to open a browser window (#58)
* Add option to skip image build and just create Dockerfile and context (#60)
* Refactor code and improve test coverage (#40, #80)

## Changes in 0.1.1

* Improve automated parameter extraction (#9)
* Handle notebooks without parameters (#11)
* Handle non-code cells (#12)
* Ignore magic commands in input notebooks (#14)
* Add NDVI sample notebook
* Improve STAC output (#19)
* Tweak CWL format (#24)
* Use micromamba entry point in Docker image (#26)
* Allow setting of CWL workflow ID (#29)
* Support in-notebook configuration of workflow ID, environment file,
  and container image tag (#30, #33)
* Support writing of stage-out STAC by notebook (#32)
* Make viewer work on non-default ports (#21)
* Improve dynamic example notebook
* Support NetCDF output (#28)
* Improve documentation (#22)
* Make extracted parameter order deterministic (#37)
* Improve unit test coverage (#5)

## Changes in 0.1.0

* Initial release
