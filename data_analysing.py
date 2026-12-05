
import numpy as np
import pandas as pd
import matplotlib.pyplot as plt

from scipy.optimize import minimize
from scipy.special import expit
from sklearn.metrics import (
    accuracy_score,
    roc_auc_score,
    log_loss,
    brier_score_loss
)
from sklearn.model_selection import GroupKFold

# ============================================================
# 1. LOAD AND PREPARE DATA
# ============================================================

df = pd.read_csv("study_data/choices.csv")

df["is_catch_trial"] = (
    df["is_catch_trial"]
    .astype(str)
    .str.lower()
    .isin(["true", "1", "yes"])
)

# Keep answered, non-catch trials
data = df[
    (~df["is_catch_trial"]) &
    (df["chosen_option"].notna())
].copy()

# Identify participants with exactly 240 answered regular trials
participant_counts = data.groupby("participant_id").size()

completed_participants = participant_counts[
    participant_counts == 240
].index

data = data[
    data["participant_id"].isin(completed_participants)
].copy()

# Binary outcome: 1 = task selected, 0 = no-task selected
data["y"] = (
    data["chosen_option"]
    .astype(str)
    .str.lower()
    .eq("task")
    .astype(int)
)

data["R"] = pd.to_numeric(data["task_reward_r"])
data["T"] = pd.to_numeric(data["duration_minutes"])
data["E"] = pd.to_numeric(data["n_back_level"])
data["X"] = pd.to_numeric(data["alternative_reward_x"])

data = data.dropna(subset=["y", "R", "T", "E", "X"])

data = data[
    (data["T"] > 0) &
    (data["R"] >= 0) &
    (data["X"] >= 0) &
    (data["E"] >= 0)
].copy()

print("Completed participants:", data["participant_id"].nunique())
print("Answered regular trials:", len(data))
print("Task selection rate:", round(data["y"].mean(), 3))

print("\nTrials per participant:")
print(data.groupby("participant_id").size().describe())

# ============================================================
# 2. ARRAYS
# ============================================================

R = data["R"].to_numpy(dtype=float)
T = data["T"].to_numpy(dtype=float)
E = data["E"].to_numpy(dtype=float)
X = data["X"].to_numpy(dtype=float)

y = data["y"].to_numpy(dtype=int)
groups = data["participant_id"].to_numpy()


# ============================================================
# 3. CANDIDATE EQUATIONS
# ============================================================

# All models predict:
# P(task) = sigmoid(z)

def model_predict(params, model, R, T, E, X):

    if model == "M1":
        b0, br, bt, be, bx = params

        z = (
            b0 +
            br * R +
            bt * T +
            be * E +
            bx * X
        )

    elif model == "M2":
        b0, br, bt, be, bx, c = params

        z = (
            b0 +
            br * R +
            bt * T +
            be * E +
            bx * X +
            c * T * E
        )

    elif model == "M3":
        b0, s, bx, a, b, q, p = params

        SV = R - T**q * (a + b * E**p)

        z = b0 + s * SV + bx * X

    elif model == "M4":
        b0, s, bx, a, b, c = params

        denominator = 1 + a*T + b*E + c*T*E
        SV = R / denominator

        z = b0 + s * SV + bx * X

    elif model == "M5":
        b0, s, bx, a, b, c, q, p = params

        exponent = (
            a * T**q +
            b * E**p +
            c * (T * E)**q
        )

        SV = R * np.exp(-np.clip(exponent, 0, 50))

        z = b0 + s * SV + bx * X

    return expit(np.clip(z, -500, 500))


# ============================================================
# 4. MODEL INITIAL VALUES AND BOUNDS
# ============================================================

model_settings = {

    "M1": {
        "initial": [0, 0.1, -0.1, -0.1, -0.1],
        "bounds": [(None, None)] * 5
    },

    "M2": {
        "initial": [0, 0.1, -0.1, -0.1, -0.1, 0],
        "bounds": [(None, None)] * 6
    },

    "M3": {
        "initial": [0, 0.1, -0.1, 0.1, 0.1, 1, 1],
        "bounds": [
            (None, None),
            (0, None),
            (None, None),
            (0, 20),
            (0, 20),
            (0.1, 3),
            (0.1, 3)
        ]
    },

    "M4": {
        "initial": [0, 0.1, -0.1, 0.1, 0.1, 0.01],
        "bounds": [
            (None, None),
            (0, None),
            (None, None),
            (0, 20),
            (0, 20),
            (0, 20)
        ]
    },

    "M5": {
        "initial": [0, 0.1, -0.1, 0.01, 0.01, 0.001, 1, 1],
        "bounds": [
            (None, None),
            (0, None),
            (None, None),
            (0, 5),
            (0, 5),
            (0, 5),
            (0.1, 3),
            (0.1, 3)
        ]
    }
}


# ============================================================
# 5. FITTING FUNCTION
# ============================================================

def fit_model(model, R, T, E, X, y):

    settings = model_settings[model]

    def objective(params):

        probabilities = model_predict(
            params, model, R, T, E, X
        )

        probabilities = np.clip(
            probabilities, 1e-10, 1 - 1e-10
        )

        # Negative log-likelihood
        loss = -np.sum(
            y * np.log(probabilities) +
            (1-y) * np.log(1-probabilities)
        )

        return loss

    result = minimize(
        objective,
        settings["initial"],
        method="L-BFGS-B",
        bounds=settings["bounds"],
        options={"maxiter": 5000}
    )

    if not result.success:
        print(f"Warning: {model} optimizer: {result.message}")

    return result.x, result.fun


# ============================================================
# 6. FIT ALL MODELS
# ============================================================

models = ["M1", "M2", "M3", "M4", "M5"]

fitted_models = {}
comparison = []
predictions = {}

n = len(y)

for model in models:

    params, nll = fit_model(model, R, T, E, X, y)

    fitted_models[model] = params

    p = model_predict(params, model, R, T, E, X)
    predictions[model] = p

    k = len(params)

    aic = 2*k + 2*nll
    bic = np.log(n)*k + 2*nll

    comparison.append({
        "Model": model,
        "Parameters": k,
        "Negative Log Likelihood": nll,
        "AIC": aic,
        "BIC": bic,
        "Accuracy": accuracy_score(y, p >= 0.5),
        "AUC": roc_auc_score(y, p),
        "Brier Score": brier_score_loss(y, p)
    })

comparison_df = pd.DataFrame(comparison)
comparison_df = comparison_df.sort_values("AIC")

print("\nMODEL COMPARISON")
print(comparison_df.to_string(index=False))

comparison_df.to_csv("model_comparison.csv", index=False)


# ============================================================
# 7. PARTICIPANT-LEVEL CROSS VALIDATION
# ============================================================

# Each fold holds out entire participants.
# This tests generalisation to unseen participants.

cv = GroupKFold(n_splits=5)

cv_results = []

for model in models:

    fold_results = []

    for train_idx, test_idx in cv.split(R, y, groups):

        params, _ = fit_model(
            model,
            R[train_idx],
            T[train_idx],
            E[train_idx],
            X[train_idx],
            y[train_idx]
        )

        p = model_predict(
            params,
            model,
            R[test_idx],
            T[test_idx],
            E[test_idx],
            X[test_idx]
        )

        p = np.clip(p, 1e-10, 1-1e-10)

        fold_results.append({
            "Accuracy": accuracy_score(
                y[test_idx], p >= 0.5
            ),
            "AUC": roc_auc_score(y[test_idx], p),
            "Log Loss": log_loss(y[test_idx], p),
            "Brier Score": brier_score_loss(y[test_idx], p)
        })

    result_df = pd.DataFrame(fold_results)

    cv_results.append({
        "Model": model,
        "Accuracy": result_df["Accuracy"].mean(),
        "AUC": result_df["AUC"].mean(),
        "Log Loss": result_df["Log Loss"].mean(),
        "Brier Score": result_df["Brier Score"].mean()
    })

cv_df = pd.DataFrame(cv_results).sort_values("Log Loss")

print("\nPARTICIPANT-LEVEL CROSS VALIDATION")
print(cv_df.to_string(index=False))

cv_df.to_csv("cross_validation.csv", index=False)


# ============================================================
# 8. SAVE PREDICTIONS
# ============================================================

prediction_df = data[
    ["participant_id", "trial_number", "chosen_option"]
].copy()

for model in models:
    prediction_df[f"{model}_probability"] = predictions[model]

prediction_df.to_csv("predictions.csv", index=False)


# ============================================================
# 9. PLOT ACTUAL VS PREDICTED CHOICE RATES
# ============================================================

best_model = comparison_df.iloc[0]["Model"]

data_plot = data.copy()
data_plot["predicted_probability"] = predictions[best_model]

# Group trials by predicted probability
data_plot["probability_group"] = pd.qcut(
    data_plot["predicted_probability"],
    q=10,
    duplicates="drop"
)

grouped = data_plot.groupby(
    "probability_group", observed=True
).agg(
    predicted=("predicted_probability", "mean"),
    actual=("y", "mean"),
    count=("y", "size")
)

plt.figure(figsize=(7, 6))

plt.plot(
    grouped["predicted"],
    grouped["actual"],
    marker="o",
    label="Observed"
)

plt.plot(
    [0, 1], [0, 1],
    linestyle="--",
    label="Perfect calibration"
)

plt.xlabel("Predicted probability of choosing task")
plt.ylabel("Actual task selection rate")
plt.title(f"Calibration: {best_model}")
plt.legend()
plt.tight_layout()
plt.savefig("calibration_plot.png", dpi=300)
plt.show()


# ============================================================
# 10. PRINT BEST MODEL EQUATION
# ============================================================

print("\nBEST MODEL:", best_model)
print("Fitted parameters:", fitted_models[best_model])

print("\nAll outputs saved:")
print("- model_comparison.csv")
print("- cross_validation.csv")
print("- predictions.csv")
print("- calibration_plot.png")
