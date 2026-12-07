from pydantic import BaseModel, ConfigDict


class ResponseModel(BaseModel):
    """Base of what the API returns: a field with a default is always sent, so
    the OpenAPI schema (and the frontend's types) mark it required."""

    model_config = ConfigDict(json_schema_serialization_defaults_required=True)
