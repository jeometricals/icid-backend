from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException

from api.queries.idr_features import (
    clear_feature_attribution,
    get_project_feature,
    feature_in_default_scope,
    set_feature_attribution,
)
from api.schemas.auth import UserOut
from api.schemas.feature import DWU_TYPE
from api.schemas.idr_feature import IdrFeatures, IdrFeaturesResponse
from api.services.auth import current_user, demo_idr_fence
from api.services.idr_features import IdrFeatureError, idr_features
from api.v1.idr_flags import attribution_editor, load_idr

# A router under /v1/idrs, for the detectable warning units (DWUs) an IDR covers (pilot sweep #3 D'). A demo user reaches only their
# own IDRs.
router = APIRouter(prefix="/v1/idrs", tags=["IDR DWUs"], dependencies=[Depends(current_user), Depends(demo_idr_fence)])


def _response(idr: dict[str, Any], message: str) -> IdrFeaturesResponse:
    """
    Read an IDR's features into the response.
    Takes the IDR dict and the message.
    Returns an IdrFeaturesResponse; raises 500 when the features can't be read.
    """
    try:
        data = idr_features(idr)
    except IdrFeatureError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    return IdrFeaturesResponse(status="success", message=message, data=IdrFeatures.model_validate(data))


def _project_feature(idr: dict[str, Any], feature_id: UUID) -> dict[str, Any]:
    """
    Fetch a DWU an IDR's override names, which must be a detectable warning of its project's and not claimed by another IDR.
    Takes the IDR dict and the feature's uuid.
    Returns the feature dict; raises 404 (no such feature in the IDR's project) and 409 (another IDR claimed it).
    """
    feature = get_project_feature(feature_id)
    if feature is None or feature["project_id"] != idr["project_id"] or feature["feature_type"] != DWU_TYPE:
        raise HTTPException(status_code=404, detail="DWU not found in this IDR's project")
    if feature["claimed_by_idr_id"] is not None and feature["claimed_by_idr_id"] != idr["idr_id"]:
        number = feature["claimed_by_idr_number"] or "without a number"
        raise HTTPException(status_code=409, detail=f"DWU is claimed by IDR {number}")
    return feature


def _in_default_scope(idr: dict[str, Any], feature_id: UUID) -> bool:
    """
    Whether the IDR holds a feature by default (it is on one of the sites its reports imported).
    Takes the IDR dict and the feature's uuid.
    Returns True or False; raises 500 when it can't be told.
    """
    in_scope = feature_in_default_scope(idr["idr_id"], feature_id)
    if in_scope is None:
        raise HTTPException(status_code=500, detail="Failed to read the IDR's imported sites")
    return in_scope


@router.get("/{idr_id}/attributed-features", response_model=IdrFeaturesResponse)
def get_idr_features(idr_id: UUID) -> IdrFeaturesResponse:
    """
    List the detectable warning units (DWUs) an IDR covers and what they come to per pay item. Before approval it is live: the live features on the sites its reports imported and those included by an override, each attributed, excluded or claimed by another IDR, rolled up from the attributed ones. Once approved it is frozen: the features it claimed, and the rollup it wrote at approval. For anyone who can read the IDR.
    Takes the IDR uuid as a path parameter.
    Returns an IdrFeaturesResponse; raises 404 for an unknown IDR and 500 when the features can't be read.
    """
    return _response(load_idr(idr_id), "IDR DWUs")


@router.post("/{idr_id}/attributed-features/{feature_id}/exclude", response_model=IdrFeaturesResponse)
def exclude_idr_feature(feature_id: UUID, idr: dict = Depends(attribution_editor),
                        user: UserOut = Depends(current_user)) -> IdrFeaturesResponse:
    """
    Leave a feature out of an IDR: one on the sites its reports imported is excluded by an override; one it had included is dropped back out. Excluding one already out changes nothing. Who may: as for flags.
    Takes the feature uuid as a path parameter, the IDR (loaded and checked as for flags) and the signed-in user.
    Returns the IDR's features (IdrFeaturesResponse); raises 403, 404 and 409 as the flag routes do, 404 (no such DWU in its project, or a feature that isn't a DWU) and 409 (another IDR claimed it).
    """
    _project_feature(idr, feature_id)
    if _in_default_scope(idr, feature_id):
        done = set_feature_attribution(idr["idr_id"], feature_id, "exclude", user.uuid)
    else:
        done = clear_feature_attribution(idr["idr_id"], feature_id)
    if done is None:
        raise HTTPException(status_code=500, detail="Failed to exclude the DWU")
    return _response(idr, "DWU excluded")


@router.post("/{idr_id}/attributed-features/{feature_id}/include", response_model=IdrFeaturesResponse)
def include_idr_feature(feature_id: UUID, idr: dict = Depends(attribution_editor),
                        user: UserOut = Depends(current_user)) -> IdrFeaturesResponse:
    """
    Put a feature back into an IDR: one on the sites its reports imported loses its exclusion; one from elsewhere in its project is included by an override. Including one already in changes nothing. Who may: as for flags.
    Takes the feature uuid as a path parameter, the IDR (loaded and checked as for flags) and the signed-in user.
    Returns the IDR's features (IdrFeaturesResponse); raises 403, 404 and 409 as the flag routes do, 404 (no such DWU in its project, or a feature that isn't a DWU), 400 (a deleted feature, or one on a deleted page, PIR or property) and 409 (another IDR claimed it).
    """
    feature = _project_feature(idr, feature_id)
    if feature["deleted"]:
        raise HTTPException(status_code=400, detail="DWU is deleted")
    if _in_default_scope(idr, feature_id):
        done = clear_feature_attribution(idr["idr_id"], feature_id)
    else:
        done = set_feature_attribution(idr["idr_id"], feature_id, "include", user.uuid)
    if done is None:
        raise HTTPException(status_code=500, detail="Failed to include the DWU")
    return _response(idr, "DWU included")
