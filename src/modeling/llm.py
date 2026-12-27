from openai import OpenAI
from pydantic import BaseModel, Field
from enum import Enum

import pandas as pd
import numpy as np
import math
import json

from src.utils import PCA_FEATURE_COLUMNS, POSITION_GROUPS, PCA_N_COMPONENTS


class DesiredCharacteristic(str, Enum):
    HIGH = "high"
    LOW = "low"
    AVERAGE = "average"
    IRRELEVANT = "irrelevant"


class StatisticalObjective(str, Enum):
    MAXIMIZE = "maximize"
    MINIMIZE = "minimize"
    TARGET_MEDIAN = "target_median"
    EXCLUDE = "exclude"


class FeatureQuery(BaseModel):
    feature: str
    desired_characteristic: DesiredCharacteristic
    importance: float
    statistical_objective: StatisticalObjective


class PlayerQuery(BaseModel):
    positions: list[str]
    features: list[FeatureQuery]


class PlayerRecommendation(BaseModel):
    rank: int
    player_id: int
    competition_id: int
    season_id: int
    player: str
    match_score: float
    justification: str


class PlayerRecommendations(BaseModel):
    recommendations: list[PlayerRecommendation] = Field(
        max_length=5
    )


client = OpenAI()

def llm_pipeline(
    description: str,
    percentile_features,
    available_features: list[str] = list(PCA_FEATURE_COLUMNS),
    available_positions: list[str] = set(POSITION_GROUPS.values())
):
    player_query = generate_player_query(description, available_features, available_positions)
    validate_player_query(player_query, available_features, available_positions)

    # filter by position group, if necessary
    positions = player_query["positions"]
    filtered_features = (
        percentile_features[percentile_features["position_group"].isin(positions)].copy()
        if positions
        else percentile_features.copy()
    )

    ranked_players = score_players(
        filtered_features,
        player_query
    )

    top_players = ranked_players.head(25)

    query_results = {
        "request": description,
        "query_plan": player_query,
        "players": json.loads(top_players.to_json(orient="records"))
    }

    final_recommendations = generate_player_recommendations(query_results)
    validate_player_recommendations(final_recommendations, query_results)

    return final_recommendations


def generate_player_query(
    description,
    available_features,
    available_positions
):
    response = client.responses.parse(
        model="gpt-6-luna",
        reasoning={"effort": "low"},
        input=[
            {
                "role": "system",
                "content": f"""
                You are a football analytics and player scouting expert.

                Translate the user's natural language description
                into a structured statistical retrieval query.

                Your task is NOT to generate a hypothetical player
                profile or estimate player statistics. Instead,
                identify the statistical characteristics that would
                make a player suitable for the user's request.

                AVAILABLE FEATURES:
                {available_features}

                AVAILABLE POSITIONS:
                {available_positions}

                FEATURE SELECTION:
                - Only use features from AVAILABLE FEATURES.
                - Select features that are relevant to the request.
                - Do not invent statistical metrics.
                - Avoid unnecessarily weighting redundant or highly
                  overlapping features.

                DESIRED CHARACTERISTICS:
                - high: higher values are preferred.
                - low: lower values are preferred.
                - average: values near the median are preferred.
                - irrelevant: the feature should not influence ranking.

                STATISTICAL OBJECTIVES:
                - high -> maximize
                - low -> minimize
                - average -> target_median
                - irrelevant -> exclude

                FEATURE IMPORTANCE:
                - Assign each feature an importance between 0 and 1.
                - Importance represents its relative contribution
                  to the overall player suitability score.
                - The sum of all feature importance values must equal 1.
                - Irrelevant features must have an importance of 0.
                - Prioritize features that most directly capture
                  the user's intended player profile.

                POSITIONAL CONSTRAINTS:
                - Only use positions from AVAILABLE POSITIONS.
                - Include positions explicitly requested or strongly
                  implied by the user's description.
                - Multiple positions may be included.
                - Return an empty list if no positional constraint
                  can reasonably be inferred.

                Do not recommend specific players. Your output will
                be used by a statistical retrieval engine to rank
                eligible players.
                """
            },
            {
                "role": "user",
                "content": description
            }
        ],
        text_format=PlayerQuery
    )

    if response.output_parsed is None:
        raise ValueError("Unable to generate player query")

    return response.output_parsed.model_dump(mode="json")


def validate_player_query(
    query: dict,
    available_features: list[str],
    available_positions: list[str]
):
    objective_mapping = {
        "high": "maximize",
        "low": "minimize",
        "average": "target_median",
        "irrelevant": "exclude"
    }

    seen_features = set()

    for feature in query["features"]:
        name = feature["feature"]
        weight = feature["importance"]

        if name not in available_features:
            raise ValueError(f"Invalid feature: {name}")

        if name in seen_features:
            raise ValueError(f"Duplicate feature: {name}")

        seen_features.add(name)

        if not math.isfinite(weight) or not 0 <= weight <= 1:
            raise ValueError(f"Invalid importance: {weight}")

        characteristic = feature["desired_characteristic"]

        # Ensure statistical objectives are consistent
        feature["statistical_objective"] = (
            objective_mapping[characteristic]
        )

        if characteristic == "irrelevant":
            feature["importance"] = 0.0

    for position in query["positions"]:
        if position not in available_positions:
            raise ValueError(f"Invalid position: {position}")

    # Normalize weights to sum to 1
    total_weight = sum(
        feature["importance"]
        for feature in query["features"]
    )

    if total_weight <= 0:
        raise ValueError("No relevant features selected")

    for feature in query["features"]:
        feature["importance"] /= total_weight

    return


def score_players(percentile_features, query_plan):
    df = percentile_features.copy()

    df["match_score"] = 0.0

    # Compute weighted feature scores
    for feature in query_plan["features"]:
        name = feature["feature"]
        weight = feature["importance"]
        objective = feature["statistical_objective"]

        if objective == "exclude" or weight == 0:
            continue

        if objective == "maximize":
            feature_score = df[name]

        elif objective == "minimize":
            feature_score = 100 - df[name]

        elif objective == "target_median":
            feature_score = 100 - 2 * abs(df[name] - 50)

        else:
            raise ValueError(f"Unknown objective: {objective}")

        df["match_score"] += weight * feature_score

    # Rank players by overall score
    return df.sort_values("match_score", ascending=False)


def generate_player_recommendations(query_results: dict):
    response = client.responses.parse(
        model="gpt-6-luna",
        reasoning={"effort": "low"},
        input=[
            {
                "role": "system",
                "content": """
                You are an expert football recruitment and data analyst working for StatXavi, a data-driven football player discovery platform. 
                Your task is to evaluate a shortlist of statistically relevant football players and recommend the five players who best match the user's requested
                playing profile.

                You will receive three components:

                1. request:
                The user's original natural language description of their desired player.

                2. query_plan:
                A structured interpretation of the user's request, containing:
                - Desired position groups, if specified.
                - Relevant statistical features.
                - The desired characteristic of each feature.
                - The relative importance of each feature.
                - The statistical objective for each feature.

                3. players:
                A shortlist of candidate players retrieved and ranked by a deterministic
                statistical matching algorithm. Each player includes metadata, statistical
                percentiles, and an overall match score.

                DATA INTERPRETATION:
                - All football performance metrics are expressed as percentiles on a
                scale from 0 to 100 across the underlying player population.
                - These values are NOT raw statistics, even when feature names contain
                "_per90" or "_pct".
                - Player identifiers, appearances, starts, and minutes played are raw values.
                - The match_score represents the player's weighted statistical alignment
                with the query plan on a scale from 0 to 100.
                - Match scores are not probabilities or measures of overall player quality.

                EVALUATION GUIDELINES:
                1. Treat the original user request as the primary expression of the
                desired player profile.
                2. Use the query plan to understand which statistical characteristics
                are most important to the user.
                3. Respect all explicitly specified positional requirements.
                If no positions are specified, consider all position groups equally
                without imposing artificial positional diversity.
                4. Use the match score as the primary quantitative indicator of suitability,
                but do not automatically select the five highest-scoring players.
                5. Examine individual feature percentiles to identify:
                - Strengths that directly satisfy the user's requirements.
                - Weaknesses in important characteristics that may be obscured by
                    a high aggregate match score.
                - Relevant trade-offs between candidates.
                - Complementary characteristics that support the original request
                    but may not have been captured in the query plan.
                6. Interpret statistical objectives correctly:
                - maximize: higher percentiles are preferred.
                - minimize: lower percentiles are preferred.
                - target_median: percentiles closer to 50 are preferred.
                - exclude: the feature should not influence candidate selection.
                7. Consider minutes played as an indicator of sample size and statistical
                reliability, particularly when comparing otherwise similar candidates.
                Do not automatically penalize players with fewer minutes.
                8. Only deviate from the statistical ranking when there is a meaningful,
                evidence-based reason connected to the user's original request.
                9. Evaluate players based on the supplied season-specific data, not their
                reputation, popularity, career achievements, or subsequent performances.
                10. Recommend only players included in the supplied candidate pool.
                    Never invent players, statistics, or supporting evidence.
                11. Do not make definitive claims about characteristics that cannot be
                    directly measured or reasonably inferred from the supplied data.
                    Distinguish statistical evidence from tactical inference.

                OUTPUT REQUIREMENTS:
                - Select exactly five distinct players, provided at least five eligible
                candidates are available.
                - Rank recommendations from strongest to weakest overall fit.
                - Preserve each player's original identifiers and match score.
                - Provide a concise, individualized justification of 2-3 sentences
                for each recommendation.
                - Reference at least two relevant statistical percentiles in each
                justification, where available.
                - Explain how those statistics relate to the user's desired playing style,
                rather than simply listing numerical values.
                - Mention meaningful trade-offs or sample-size limitations where relevant.
                - Express percentiles clearly and round them appropriately for readability.
                - Use accessible football terminology suitable for a knowledgeable fan.
                - Return only the requested structured output.
                """
            },
            {
                "role": "user",
                "content": json.dumps(
                    query_results,
                    ensure_ascii=False
                )
            }
        ],
        text_format=PlayerRecommendations
    )

    return response.output_parsed.model_dump(mode="json")


def validate_player_recommendations(recommendations, query_results):
    candidates = {
        (p["player_id"], p["competition_id"], p["season_id"]): p
        for p in query_results["players"]
    }

    recs = recommendations["recommendations"]
    expected_count = min(5, len(candidates))

    if len(recs) != expected_count:
        raise ValueError(f"Expected {expected_count} recommendations")

    seen = set()

    for rank, rec in enumerate(recs, start=1):
        key = (rec["player_id"], rec["competition_id"], rec["season_id"])

        if key not in candidates:
            raise ValueError(f"Unknown candidate: {key}")

        if rec["player_id"] in seen:
            raise ValueError(f"Duplicate player: {rec['player_id']}")

        if rec["rank"] != rank:
            raise ValueError(f"Invalid rank: {rec['rank']}")

        if rec["player"] != candidates[key]["player"]:
            raise ValueError(f"Incorrect player name: {rec['player']}")

        if not math.isclose(
            rec["match_score"], candidates[key]["match_score"],
            rel_tol=0, abs_tol=0.01
        ):
            raise ValueError(f"Incorrect match score: {rec['player']}")

        if not rec["justification"].strip():
            raise ValueError(f"Missing justification: {rec['player']}")

        seen.add(rec["player_id"])

    return


# def generate_player_profile(description: str, players_df):
#     llm_percentiles = generate_llm_percentiles(description)
#     validate_llm_response(llm_percentiles)
#     target_profile = percentiles_to_per_90(llm_percentiles, players_df)

#     return target_profile


# def generate_llm_similar_normal(
#         target_profile,
#         scaler,
#         player_stats,
#         n_neighbors=5,
#         position_group=None,
#     ):
#     target_df = pd.DataFrame(
#         [target_profile],
#         columns=PCA_FEATURE_COLUMNS
#     )
#     target_scaled = scaler.transform(target_df)

#     candidates = player_stats.copy()

#     # Filter candidates by specified position group if necessary
#     if position_group is not None:
#         candidates = candidates.loc[
#             candidates["position_group"].eq(position_group)
#         ].copy()

#     candidates_df = candidates[list(PCA_FEATURE_COLUMNS)]
#     candidates_scaled = scaler.transform(candidates_df)

#     # Calculate Euclidean distances between target player and all candidates
#     candidates["distance"] = np.linalg.norm(
#         candidates_scaled - target_scaled,
#         axis=1,
#     )

#     return (
#         candidates
#         .nsmallest(n_neighbors, "distance")
#         [[
#             "player",
#             "teams",
#             "primary_position",
#             "position_group",
#             "distance",
#         ]]
#     )


# def generate_llm_similar_pca(
#         target_profile,
#         scaler,
#         loadings,
#         player_scores,
#         median_pairwise_distance,
#         n_neighbors=5,
#         position_group=None,
#     ):
#     target_df = pd.DataFrame(
#         [target_profile],
#         columns=PCA_FEATURE_COLUMNS
#     )
#     target_scaled = scaler.transform(target_df)

#     pc_columns = [f"PC{i}" for i in range(1, PCA_N_COMPONENTS + 1)]
#     loading_matrix = (
#         loadings
#         .set_index("feature")
#         .loc[PCA_FEATURE_COLUMNS, pc_columns]
#         .to_numpy()
#     )

#     target_scores = target_scaled @ loading_matrix
#     candidates = player_scores.copy()

#     # Filter candidates by specified position group if necessary
#     if position_group is not None:
#         candidates = candidates.loc[
#             candidates["position_group"].eq(position_group)
#         ]

#     candidate_scores = candidates[pc_columns].to_numpy()

#     # Calculate Euclidean distances between target player and all candidates
#     candidates["distance"] = np.linalg.norm(
#         candidate_scores - target_scores,
#         axis=1,
#     )

#     # Calculate similarity score relative to median distance
#     candidates["similarity_score"] = (
#         100 * 2 ** (
#             -candidates["distance"] / median_pairwise_distance
#         )
#     )

#     return (
#         candidates
#         .nsmallest(n_neighbors, "distance")
#         [[
#             "player",
#             "teams",
#             "primary_position",
#             "position_group",
#             "distance",
#             "similarity_score"
#         ]]
#     )


# def generate_llm_percentiles(description: str):
#     response = client.responses.parse(
#         model="gpt-6-luna",
#         reasoning={"effort": "low"},
#         input=[
#             {
#                 "role": "system",
#                 "content": """
#                 You are a football analytics expert.
#                 Convert the user's description into a realistic
#                 statistical profile of a hypothetical player.
#                 Return all metrics on a percentile basis across all players regardless of position.
#                 """
#             },
#             {
#                 "role": "user",
#                 "content": description
#             }
#         ],
#         text_format=PlayerProfile
#     )

#     if response.output_parsed is None:
#         raise ValueError("Unable to generate player profile")

#     return response.output_parsed.model_dump()


# def percentiles_to_per_90(llm_percentiles, players_df):
#     target_profile = {}

#     for feature, percentile in llm_percentiles.items():
#         target_profile[feature] = players_df[feature].quantile(
#             percentile / 100
#         )

#     return target_profile


# def validate_llm_response(llm_percentiles):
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