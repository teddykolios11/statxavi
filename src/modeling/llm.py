from openai import OpenAI
from pydantic import create_model

import pandas as pd
import numpy as np

from src.utils import PCA_FEATURE_COLUMNS, PCA_N_COMPONENTS

client = OpenAI()

PlayerProfile = create_model(
    "PlayerProfile",
    **{feature: (float, ...) for feature in PCA_FEATURE_COLUMNS}
)

def generate_player_profile(description: str, players_df):
    llm_percentiles = generate_llm_percentiles(description)
    validate_llm_response(llm_percentiles)
    target_profile = percentiles_to_per_90(llm_percentiles, players_df)

    return target_profile


def generate_llm_similar_players(
        target_profile,
        scaler,
        loadings,
        player_scores,
        median_pairwise_distance,
        n_neighbors=5,
        position_group=None,
    ):
    target_df = pd.DataFrame(
        [target_profile],
        columns=PCA_FEATURE_COLUMNS
    )
    target_scaled = scaler.transform(target_df)

    pc_columns = [f"PC{i}" for i in range(1, PCA_N_COMPONENTS + 1)]
    loading_matrix = (
        loadings
        .set_index("feature")
        .loc[PCA_FEATURE_COLUMNS, pc_columns]
        .to_numpy()
    )

    target_scores = target_scaled @ loading_matrix
    candidates = player_scores.copy()

    # Filter candidates by specified position group if necessary
    if position_group is not None:
        candidates = candidates.loc[
            candidates["position_group"].eq(position_group)
        ]

    candidate_scores = candidates[pc_columns].to_numpy()

    # Calculate Euclidean distances between target player and all candidates
    candidates["distance"] = np.linalg.norm(
        candidate_scores - target_scores,
        axis=1,
    )

    # Calculate similarity score relative to median distance
    candidates["similarity_score"] = (
        100 * 2 ** (
            -candidates["distance"] / median_pairwise_distance
        )
    )

    return (
        candidates
        .nsmallest(n_neighbors, "distance")
        [[
            "player",
            "teams",
            "primary_position",
            "position_group",
            "distance",
            "similarity_score"
        ]]
    )


def generate_llm_percentiles(description: str):
    response = client.responses.parse(
        model="gpt-6-luna",
        reasoning={"effort": "low"},
        input=[
            {
                "role": "system",
                "content": """
                You are a football analytics expert.
                Convert the user's description into a realistic
                statistical profile of a hypothetical player.
                Return all metrics on a percentile basis across all players regardless of position.
                """
            },
            {
                "role": "user",
                "content": description
            }
        ],
        text_format=PlayerProfile
    )

    if response.output_parsed is None:
        raise ValueError("Unable to generate player profile")

    return response.output_parsed.model_dump()


def percentiles_to_per_90(llm_percentiles, players_df):
    target_profile = {}

    for feature, percentile in llm_percentiles.items():
        target_profile[feature] = players_df[feature].quantile(
            percentile / 100
        )

    return target_profile


def validate_llm_response(llm_percentiles):
    for feature in PCA_FEATURE_COLUMNS:
        if feature not in llm_percentiles:
            raise ValueError(f"Missing percentile for {feature}")

        value = llm_percentiles[feature]

        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not 0 <= value <= 100
        ):
            raise ValueError(f"Invalid percentile for {feature}: {value}")

    unexpected = set(llm_percentiles) - set(PCA_FEATURE_COLUMNS)

    if unexpected:
        raise ValueError(f"Unexpected features: {unexpected}")

    return