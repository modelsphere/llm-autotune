The pure Python llm-metric-schema wheel is built from the public LLMBench
repository, packages/metric-schema, using uv 0.9.22. No local sibling checkout
or LLMBench service is needed to build Core. The wheel hash is in uv.lock.

To update, bump the package version at source, run uv build --wheel in that
package, copy the wheel here and refresh pyproject.toml and uv.lock together.
Run LLMBench's platform/backend/tests/test_metric_schema.py with both installed
interpreters to check compatibility before changing the pin.

From 0.2.0 onwards, run test_measurement_schema.py alongside test_metric_schema.py.
The catalog and measurement formats have their own versions, independent of the
package version.
