// Copyright 2024 ROBOTIS CO., LTD.
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//     http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

#include "omy_leader_sync_controller/leader_sync_gravity_compensation_controller.hpp"

#include <algorithm>
#include <cmath>
#include <cstdio>
#include <sstream>
#include <stdexcept>
#include <string>
#include <vector>

#include "controller_interface/helpers.hpp"
#include "rclcpp/rclcpp.hpp"

namespace omy_leader_sync_controller
{

LeaderSyncGravityCompensationController::LeaderSyncGravityCompensationController()
: controller_interface::ControllerInterface(),
  dither_switch_(false)
{
}

controller_interface::InterfaceConfiguration
LeaderSyncGravityCompensationController::command_interface_configuration() const
{
  controller_interface::InterfaceConfiguration config;
  config.type = controller_interface::interface_configuration_type::INDIVIDUAL;

  for (const auto & joint_name : joint_names_) {
    for (const auto & interface_type : command_interface_types_) {
      config.names.push_back(joint_name + "/" + interface_type);
    }
  }

  return config;
}

controller_interface::InterfaceConfiguration
LeaderSyncGravityCompensationController::state_interface_configuration() const
{
  controller_interface::InterfaceConfiguration config;
  config.type = controller_interface::interface_configuration_type::INDIVIDUAL;

  for (const auto & joint_name : joint_names_) {
    for (const auto & interface_type : state_interface_types_) {
      config.names.push_back(joint_name + "/" + interface_type);
    }
  }

  return config;
}

controller_interface::return_type LeaderSyncGravityCompensationController::update(
  [[maybe_unused]] const rclcpp::Time & time, const rclcpp::Duration & period)
{
  auto assign_point_from_interface =
    [&](std::vector<double> & target_vec, const auto & joint_interface) {
      for (size_t index = 0; index < n_joints_; ++index) {
        target_vec[index] = joint_interface[index].get().get_optional().value_or(0.0);
      }
    };

  assign_point_from_interface(joint_positions_, joint_state_interface_[0]);
  assign_point_from_interface(joint_velocities_, joint_state_interface_[1]);

  // Preserve unscaled velocities for startup sync PD damping before stock scaling (0.05)
  raw_joint_velocities_ = joint_velocities_;
  constexpr double kSyncVelLpfAlpha = 0.2;
  for (size_t i = 0; i < n_joints_; ++i) {
    if (!sync_initialized_) {
      filtered_raw_velocities_[i] = raw_joint_velocities_[i];
    } else {
      filtered_raw_velocities_[i] +=
        kSyncVelLpfAlpha * (raw_joint_velocities_[i] - filtered_raw_velocities_[i]);
    }
  }

  // Apply velocity scaling factors from parameters
  for (size_t i = 0; i < joint_velocities_.size(); ++i) {
    joint_velocities_[i] = joint_velocities_[i] * params_.input_velocity_scaling_factors[i];
  }

  auto flush_bool_pub =
    [](
    bool & pending_flag,
    bool & published_flag,
    std::shared_ptr<realtime_tools::RealtimePublisher<std_msgs::msg::Bool>> & rt_pub) {
      if (pending_flag && !published_flag && rt_pub) {
        std_msgs::msg::Bool msg;
        msg.data = true;
        if (rt_pub->try_publish(msg)) {
          published_flag = true;
          pending_flag = false;
        }
      }
    };

  flush_bool_pub(sync_ready_pending_publish_, sync_ready_published_, realtime_sync_ready_pub_);
  flush_bool_pub(nudge_pending_publish_, nudge_published_, realtime_nudge_pub_);
  flush_bool_pub(
    torque_released_pending_publish_, torque_released_published_, realtime_torque_released_pub_);

  if (sync_state_ == SyncState::ZERO_TORQUE) {
    for (size_t i = 0; i < n_joints_; ++i) {
      const bool set_ok = joint_command_interface_[0][i].get().set_value(0.0);
      if (!set_ok) {
        RCLCPP_ERROR(
          get_node()->get_logger(), "Failed to reset zero torque for joint %zu", i);
      }
    }
    previous_velocities_ = joint_velocities_;
    dither_switch_ = !dither_switch_;
    return controller_interface::return_type::OK;
  }

  double dt = period.seconds();
  if (dt <= 0.0 || dt > 0.1) {
    dt = 1.0 / 300.0;
  }

  const bool sync_active = (sync_state_ != SyncState::DISABLED);

  // Calculate acceleration from velocity using finite difference (pure gravity comp mode only)
  std::vector<double> joint_accelerations(n_joints_, 0.0);
  if (!sync_active) {
    for (size_t i = 0; i < n_joints_; ++i) {
      joint_accelerations[i] = (joint_velocities_[i] - previous_velocities_[i]) / dt *
        params_.input_acceleration_scaling_factors[i];
    }
  }

  // Create KDL objects for computation
  KDL::TreeIdSolver_RNE idsolver(tree_, KDL::Vector(0, 0, -9.81));
  KDL::JntArray q(tree_.getNrOfJoints());
  KDL::JntArray q_dot(tree_.getNrOfJoints());
  KDL::JntArray q_ddot(tree_.getNrOfJoints());
  KDL::JntArray torques(tree_.getNrOfJoints());

  for (size_t i = 0; i < joint_names_.size(); ++i) {
    q(i) = joint_positions_[i];
    // During startup sync, use pure static gravity feedforward G(q) to avoid 300 Hz finite-diff chatter
    q_dot(i) = sync_active ? 0.0 : joint_velocities_[i];
    q_ddot(i) = sync_active ? 0.0 : joint_accelerations[i];
  }

  // Compute gravity compensation torques
  idsolver.CartToJnt(q, q_dot, q_ddot, f_ext_, torques);

  // Optional spring effect on joint 2 (pure gravity comp mode only)
  if (!sync_active && params_.enable_spring_effect) {
    if (q(2) < 0.5) {
      torques(2) += std::abs(q(2) - 0.5) * 2.5;
    }
  }

  // Stock leader sync function on self-collision flag
  const double gain_joint_1_to_3 = 6.0;
  const double default_gain = 1.0;
  const bool collision = *collision_flag_buffer_.readFromRT();

  if (collision && has_follower_data_) {
    auto follower_positions_ptr = follower_joint_positions_buffer_.readFromRT();
    if (follower_positions_ptr) {
      for (size_t i = 0; i < n_joints_; ++i) {
        const double error = (*follower_positions_ptr)[i] - joint_positions_[i];
        const double gain = (i <= 2) ? gain_joint_1_to_3 : default_gain;
        torques(i) += gain * error;
      }
    }
  }

  double total_output_scale = 1.0;

  // Startup pose synchronization state machine (Current-Mode PID superimposed on gravity comp)
  if (sync_state_ != SyncState::DISABLED) {
    if (!sync_initialized_) {
      start_positions_ = joint_positions_;
      double max_delta = 0.0;
      for (size_t i = 0; i < n_joints_; ++i) {
        max_delta = std::max(
          max_delta, std::abs(params_.startup_sync_target[i] - start_positions_[i]));
      }
      const double max_speed = std::max(params_.startup_sync_max_speed, 0.05);
      effective_duration_ = std::clamp(
        max_delta / max_speed,
        params_.startup_sync_min_duration,
        params_.startup_sync_max_duration);
      sync_initialized_ = true;

      std_msgs::msg::Bool init_msg;
      init_msg.data = false;
      if (realtime_sync_ready_pub_) {
        realtime_sync_ready_pub_->try_publish(init_msg);
      }
      if (realtime_nudge_pub_) {
        realtime_nudge_pub_->try_publish(init_msg);
      }
      if (realtime_torque_released_pub_) {
        realtime_torque_released_pub_->try_publish(init_msg);
      }
    }

    if (!params_.startup_sync_wait_for_nudge &&
      (sync_state_ == SyncState::MOVING || sync_state_ == SyncState::SETTLING) &&
      release_sync_received_.load())
    {
      sync_state_ = SyncState::RAMP_DOWN;
      ramp_elapsed_ = 0.0;
    }

    double pid_alpha = 1.0;
    bool use_quintic = false;
    double pos_coeff = 1.0;
    double vel_coeff = 0.0;

    switch (sync_state_) {
      case SyncState::MOVING: {
        sync_elapsed_ += dt;
        const double s = std::clamp(sync_elapsed_ / effective_duration_, 0.0, 1.0);
        const double s2 = s * s;
        const double s3 = s2 * s;
        const double s4 = s3 * s;
        const double s5 = s4 * s;
        pos_coeff = 10.0 * s3 - 15.0 * s4 + 6.0 * s5;
        vel_coeff = (30.0 * s2 - 60.0 * s3 + 30.0 * s4) / effective_duration_;
        use_quintic = true;
        pid_alpha = 1.0;
        if (sync_elapsed_ >= effective_duration_) {
          sync_state_ = SyncState::SETTLING;
          hold_elapsed_ = 0.0;
          settle_elapsed_ = 0.0;
        }
        break;
      }
      case SyncState::SETTLING: {
        hold_elapsed_ += dt;
        pid_alpha = 1.0;
        double max_err = 0.0;
        for (size_t i = 0; i < n_joints_; ++i) {
          max_err = std::max(
            max_err, std::abs(params_.startup_sync_target[i] - joint_positions_[i]));
        }
        if (max_err <= params_.startup_sync_tolerance) {
          settle_elapsed_ += dt;
        } else {
          settle_elapsed_ = 0.0;
        }
        if (!sync_ready_published_ && settle_elapsed_ >= params_.startup_sync_settle_time) {
          hold_reference_ = joint_positions_;
          sync_ready_pending_publish_ = true;
          nudge_elapsed_ = 0.0;
          if (params_.startup_sync_wait_for_nudge) {
            sync_state_ = SyncState::HOLDING_FOR_NUDGE;
          }
        }
        if (sync_state_ == SyncState::SETTLING && hold_elapsed_ >= params_.startup_sync_timeout) {
          if (params_.startup_sync_wait_for_nudge) {
            hold_reference_ = joint_positions_;
            sync_ready_pending_publish_ = true;
            nudge_elapsed_ = 0.0;
            sync_state_ = SyncState::HOLDING_FOR_NUDGE;
          } else {
            sync_state_ = SyncState::RAMP_DOWN;
            ramp_elapsed_ = 0.0;
          }
        }
        break;
      }
      case SyncState::HOLDING_FOR_NUDGE: {
        pid_alpha = 1.0;
        double max_nudge = 0.0;
        for (size_t i = 0; i < n_joints_; ++i) {
          max_nudge = std::max(
            max_nudge, std::abs(joint_positions_[i] - hold_reference_[i]));
        }
        if (max_nudge >= params_.startup_sync_nudge_threshold) {
          nudge_elapsed_ += dt;
        } else {
          nudge_elapsed_ = 0.0;
        }
        if (nudge_elapsed_ >= params_.startup_sync_nudge_confirm_time ||
          release_sync_received_.load())
        {
          nudge_pending_publish_ = true;
          ramp_elapsed_ = 0.0;
          sync_state_ = SyncState::RAMP_DOWN;
        }
        break;
      }
      case SyncState::RAMP_DOWN: {
        ramp_elapsed_ += dt;
        const double ramp_dur = std::max(params_.startup_sync_ramp_down_duration, 1e-3);
        const double ramp_alpha = std::clamp(1.0 - ramp_elapsed_ / ramp_dur, 0.0, 1.0);
        if (params_.startup_sync_disable_gravity_on_release) {
          pid_alpha = 1.0;
          total_output_scale = ramp_alpha;
        } else {
          pid_alpha = ramp_alpha;
          total_output_scale = 1.0;
        }
        if (ramp_elapsed_ >= params_.startup_sync_ramp_down_duration) {
          torque_released_pending_publish_ = true;
          sync_state_ = params_.startup_sync_disable_gravity_on_release ?
            SyncState::ZERO_TORQUE : SyncState::DISABLED;
        }
        break;
      }
      case SyncState::DISABLED:
      case SyncState::ZERO_TORQUE:
        pid_alpha = 0.0;
        break;
    }

    flush_bool_pub(sync_ready_pending_publish_, sync_ready_published_, realtime_sync_ready_pub_);
    flush_bool_pub(nudge_pending_publish_, nudge_published_, realtime_nudge_pub_);
    flush_bool_pub(
      torque_released_pending_publish_, torque_released_published_, realtime_torque_released_pub_);

    if (pid_alpha > 0.0) {
      for (size_t i = 0; i < n_joints_; ++i) {
        const double target_i = params_.startup_sync_target[i];
        const double delta_i = target_i - start_positions_[i];
        const double q_des = use_quintic ? (start_positions_[i] + delta_i * pos_coeff) : target_i;
        const double qd_des = use_quintic ? (delta_i * vel_coeff) : 0.0;

        const double err = q_des - joint_positions_[i];
        const double derr = qd_des - filtered_raw_velocities_[i];

        const double kp = params_.startup_sync_kp[i];
        const double kd = params_.startup_sync_kd[i];
        const double ki = params_.startup_sync_ki[i];
        const double i_clamp = params_.startup_sync_i_clamp[i];
        const double max_t = params_.startup_sync_max_torque[i];

        if (sync_state_ != SyncState::RAMP_DOWN &&
          sync_state_ != SyncState::ZERO_TORQUE &&
          ki > 0.0)
        {
          const double max_int = i_clamp / ki;
          integral_err_[i] = std::clamp(integral_err_[i] + err * dt, -max_int, max_int);
        }

        const double u_sync = std::clamp(
          kp * err + kd * derr + ki * integral_err_[i], -max_t, max_t);
        torques(i) += pid_alpha * u_sync;
      }
    }
  }

  // Apply friction compensation (only in pure gravity comp mode; during startup sync it acts
  // as positive velocity feedback scaled by PID torque and cancels PD damping, causing oscillation)
  for (size_t i = 0; i < tree_.getNrOfJoints(); ++i) {
    if (i >= joint_names_.size()) {
      continue;
    }

    if (!sync_active) {
      double kinetic_friction_scalar = params_.kinetic_friction_scalars[i] *
        (1.0 + std::abs(torques(i) * params_.kinetic_friction_torque_scalars[i]));

      double kinetic_friction_rate = 1.0 -
        (std::abs(q_dot(i)) * 10.0 - params_.friction_compensation_velocity_thresholds[i]);
      if (kinetic_friction_rate < 0.0) {
        kinetic_friction_rate = 0.0;
      }
      kinetic_friction_scalar *= kinetic_friction_rate;

      if (q_dot(i) > 0.0) {
        torques(i) += kinetic_friction_scalar * std::abs(q_dot(i));

        if (std::abs(torques(i)) < params_.unloaded_effort_thresholds[i]) {
          torques(i) += params_.unloaded_effort_offsets[i];
        }
      } else if (q_dot(i) < 0.0) {
        torques(i) -= kinetic_friction_scalar * std::abs(q_dot(i));

        if (std::abs(torques(i)) < params_.unloaded_effort_thresholds[i]) {
          torques(i) -= params_.unloaded_effort_offsets[i];
        }
      }

      // Static friction compensation (dithering)
      if (std::abs(q_dot(i)) < params_.static_friction_velocity_thresholds[i]) {
        if (dither_switch_) {
          torques(i) += params_.static_friction_scalars[i] * std::abs(torques(i));
        } else {
          torques(i) -= params_.static_friction_scalars[i] * std::abs(torques(i));
        }
      }
    }

    const bool set_ok = joint_command_interface_[0][i].get().set_value(
      torques(i) * params_.torque_scaling_factors[i] * total_output_scale);
    if (!set_ok) {
      RCLCPP_ERROR(
        get_node()->get_logger(), "Failed to set command value for joint %zu, interface %u", i, 0);
    }
  }

  previous_velocities_ = joint_velocities_;
  dither_switch_ = !dither_switch_;

  return controller_interface::return_type::OK;
}

controller_interface::CallbackReturn LeaderSyncGravityCompensationController::on_init()
{
  try {
    param_listener_ = std::make_shared<ParamListener>(get_node());
    params_ = param_listener_->get_params();
  } catch (const std::exception & e) {
    std::fprintf(stderr, "Exception thrown during init stage with message: %s \n", e.what());
    return CallbackReturn::ERROR;
  }

  return CallbackReturn::SUCCESS;
}

controller_interface::CallbackReturn LeaderSyncGravityCompensationController::on_configure(
  const rclcpp_lifecycle::State & /*previous_state*/)
{
  auto logger = get_node()->get_logger();

  if (!param_listener_) {
    RCLCPP_ERROR(logger, "Error encountered during init");
    return controller_interface::CallbackReturn::ERROR;
  }

  param_listener_->refresh_dynamic_parameters();
  params_ = param_listener_->get_params();

  n_joints_ = params_.joints.size();
  joint_names_ = params_.joints;
  collision_flag_buffer_.writeFromNonRT(false);
  joint_positions_.assign(n_joints_, 0.0);
  joint_velocities_.assign(n_joints_, 0.0);
  raw_joint_velocities_.assign(n_joints_, 0.0);
  filtered_raw_velocities_.assign(n_joints_, 0.0);
  previous_velocities_.assign(n_joints_, 0.0);
  start_positions_.assign(n_joints_, 0.0);
  hold_reference_.assign(n_joints_, 0.0);
  integral_err_.assign(n_joints_, 0.0);
  joint_name_to_index_.assign(joint_names_.size(), -1);
  tmp_positions_.assign(joint_names_.size(), 0.0);

  if (params_.startup_sync_enabled) {
    auto check_size = [&](const char * name, const std::vector<double> & vec) -> bool {
        if (vec.size() < n_joints_) {
          RCLCPP_ERROR(
            logger,
            "Parameter '%s' size (%zu) is smaller than joints size (%zu).",
            name, vec.size(), n_joints_);
          return false;
        }
        return true;
      };
    if (!check_size("startup_sync_target", params_.startup_sync_target) ||
      !check_size("startup_sync_kp", params_.startup_sync_kp) ||
      !check_size("startup_sync_kd", params_.startup_sync_kd) ||
      !check_size("startup_sync_ki", params_.startup_sync_ki) ||
      !check_size("startup_sync_i_clamp", params_.startup_sync_i_clamp) ||
      !check_size("startup_sync_max_torque", params_.startup_sync_max_torque))
    {
      return controller_interface::CallbackReturn::ERROR;
    }
  }

  const auto sync_ready_qos = rclcpp::QoS(1).transient_local().reliable();
  sync_ready_pub_ = get_node()->create_publisher<std_msgs::msg::Bool>(
    "/leader/sync_ready", sync_ready_qos);
  realtime_sync_ready_pub_ =
    std::make_shared<realtime_tools::RealtimePublisher<std_msgs::msg::Bool>>(sync_ready_pub_);

  nudge_pub_ = get_node()->create_publisher<std_msgs::msg::Bool>(
    "/leader/nudge_detected", sync_ready_qos);
  realtime_nudge_pub_ =
    std::make_shared<realtime_tools::RealtimePublisher<std_msgs::msg::Bool>>(nudge_pub_);

  torque_released_pub_ = get_node()->create_publisher<std_msgs::msg::Bool>(
    "/leader/torque_released", sync_ready_qos);
  realtime_torque_released_pub_ =
    std::make_shared<realtime_tools::RealtimePublisher<std_msgs::msg::Bool>>(torque_released_pub_);

  const auto release_qos = rclcpp::QoS(10).transient_local().reliable();
  release_sync_sub_ = get_node()->create_subscription<std_msgs::msg::Bool>(
    "/leader/release_sync", release_qos,
    [this](const std_msgs::msg::Bool::SharedPtr msg) {
      if (msg->data) {
        release_sync_received_.store(true);
      }
    });

  follower_joint_state_sub_ = get_node()->create_subscription<sensor_msgs::msg::JointState>(
    "/joint_states", rclcpp::QoS(10),
    [this](const sensor_msgs::msg::JointState::SharedPtr msg) {
      if (msg->name.size() != msg->position.size()) {
        RCLCPP_WARN(
          get_node()->get_logger(),
          "JointState message has mismatched name/position sizes");
        return;
      }

      if (!joint_index_initialized_) {
        for (size_t i = 0; i < joint_names_.size(); ++i) {
          auto it = std::find(msg->name.begin(), msg->name.end(), joint_names_[i]);
          if (it != msg->name.end()) {
            joint_name_to_index_[i] = static_cast<int>(std::distance(msg->name.begin(), it));
          } else {
            RCLCPP_ERROR(
              get_node()->get_logger(),
              "Joint name '%s' not found in the first joint state message",
              joint_names_[i].c_str());
            return;
          }
        }
        joint_index_initialized_ = true;
        RCLCPP_INFO(get_node()->get_logger(), "Joint index mapping initialized.");
      }

      for (size_t i = 0; i < joint_names_.size(); ++i) {
        tmp_positions_[i] = msg->position[joint_name_to_index_[i]];
      }

      follower_joint_positions_buffer_.writeFromNonRT(tmp_positions_);
      has_follower_data_ = true;
    });

  collision_flag_sub_ = get_node()->create_subscription<std_msgs::msg::Bool>(
    "/collision_flag", rclcpp::QoS(10),
    [this](const std_msgs::msg::Bool::SharedPtr msg) {
      collision_flag_buffer_.writeFromNonRT(msg->data);
    });

  if (params_.joints.empty()) {
    RCLCPP_WARN(logger, "'joints' parameter is empty.");
  }

  command_joint_names_ = params_.command_joints;
  if (command_joint_names_.empty()) {
    command_joint_names_ = params_.joints;
    RCLCPP_INFO(
      logger, "No specific joint names are used for command interfaces. Using 'joints' parameter.");
  }

  joint_command_interface_.resize(command_interface_types_.size());
  joint_state_interface_.resize(state_interface_types_.size());

  const std::string & urdf = get_robot_description();
  if (!urdf.empty()) {
    if (!kdl_parser::treeFromString(urdf, tree_)) {
      RCLCPP_ERROR(logger, "Failed to parse robot description!");
      return CallbackReturn::ERROR;
    }
    RCLCPP_INFO(logger, "[KDL] number of joints: %d", tree_.getNrOfJoints());
    q_ddot_.resize(tree_.getNrOfJoints());
  } else {
    RCLCPP_DEBUG(logger, "No URDF file given");
  }

  RCLCPP_INFO(logger, "LeaderSyncGravityCompensationController configured successfully.");
  return CallbackReturn::SUCCESS;
}

controller_interface::CallbackReturn LeaderSyncGravityCompensationController::on_activate(
  const rclcpp_lifecycle::State & /*previous_state*/)
{
  auto logger = get_node()->get_logger();

  param_listener_->refresh_dynamic_parameters();
  params_ = param_listener_->get_params();

  for (auto & iface_vec : joint_command_interface_) {
    iface_vec.clear();
  }
  for (auto & iface_vec : joint_state_interface_) {
    iface_vec.clear();
  }

  for (const auto & interface : params_.command_interfaces) {
    auto it =
      std::find(command_interface_types_.begin(), command_interface_types_.end(), interface);
    auto index = static_cast<size_t>(std::distance(command_interface_types_.begin(), it));
    if (!controller_interface::get_ordered_interfaces(
        command_interfaces_, command_joint_names_, interface, joint_command_interface_[index]))
    {
      RCLCPP_ERROR(
        logger, "Expected %zu '%s' command interfaces, got %zu.", n_joints_, interface.c_str(),
        joint_command_interface_[index].size());
      return CallbackReturn::ERROR;
    }
  }
  for (const auto & interface : params_.state_interfaces) {
    auto it =
      std::find(state_interface_types_.begin(), state_interface_types_.end(), interface);
    auto index = static_cast<size_t>(std::distance(state_interface_types_.begin(), it));
    if (!controller_interface::get_ordered_interfaces(
        state_interfaces_, params_.joints, interface, joint_state_interface_[index]))
    {
      RCLCPP_ERROR(
        logger, "Expected %zu '%s' state interfaces, got %zu.", n_joints_, interface.c_str(),
        joint_state_interface_[index].size());
      return CallbackReturn::ERROR;
    }
  }

  sync_initialized_ = false;
  sync_ready_published_ = false;
  sync_ready_pending_publish_ = false;
  nudge_published_ = false;
  nudge_pending_publish_ = false;
  torque_released_published_ = false;
  torque_released_pending_publish_ = false;
  release_sync_received_.store(false);
  sync_elapsed_ = 0.0;
  hold_elapsed_ = 0.0;
  settle_elapsed_ = 0.0;
  nudge_elapsed_ = 0.0;
  ramp_elapsed_ = 0.0;
  hold_reference_.assign(n_joints_, 0.0);
  filtered_raw_velocities_.assign(n_joints_, 0.0);
  previous_velocities_.assign(n_joints_, 0.0);
  std::fill(integral_err_.begin(), integral_err_.end(), 0.0);
  sync_state_ = params_.startup_sync_enabled ? SyncState::MOVING : SyncState::DISABLED;

  // Clear depth-1 TRANSIENT_LOCAL state from any previous episode before SwitchController returns.
  std_msgs::msg::Bool clear_msg;
  clear_msg.data = false;
  if (sync_ready_pub_) {
    sync_ready_pub_->publish(clear_msg);
  }
  if (nudge_pub_) {
    nudge_pub_->publish(clear_msg);
  }
  if (torque_released_pub_) {
    torque_released_pub_->publish(clear_msg);
  }

  RCLCPP_INFO(
    logger,
    "LeaderSyncGravityCompensationController activated (startup_sync_enabled=%s).",
    params_.startup_sync_enabled ? "true" : "false");
  return CallbackReturn::SUCCESS;
}

controller_interface::CallbackReturn LeaderSyncGravityCompensationController::on_deactivate(
  const rclcpp_lifecycle::State & /*previous_state*/)
{
  for (size_t i = 0; i < n_joints_; ++i) {
    for (size_t j = 0; j < command_interface_types_.size(); ++j) {
      const bool set_ok = command_interfaces_[i * command_interface_types_.size() + j].set_value(0.0);
      if (!set_ok) {
        RCLCPP_ERROR(
          get_node()->get_logger(),
          "Failed to reset command value for joint %zu, interface %zu", i, j);
      }
    }
  }
  for (auto & iface_vec : joint_command_interface_) {
    iface_vec.clear();
  }
  for (auto & iface_vec : joint_state_interface_) {
    iface_vec.clear();
  }
  sync_state_ = SyncState::DISABLED;
  RCLCPP_INFO(
    get_node()->get_logger(),
    "LeaderSyncGravityCompensationController deactivated successfully.");
  return CallbackReturn::SUCCESS;
}

controller_interface::CallbackReturn LeaderSyncGravityCompensationController::on_cleanup(
  const rclcpp_lifecycle::State & /*previous_state*/)
{
  dither_switch_ = false;
  tree_ = KDL::Tree();
  f_ext_.clear();
  sync_state_ = SyncState::DISABLED;
  realtime_sync_ready_pub_.reset();
  sync_ready_pub_.reset();
  realtime_nudge_pub_.reset();
  nudge_pub_.reset();
  realtime_torque_released_pub_.reset();
  torque_released_pub_.reset();
  release_sync_sub_.reset();

  RCLCPP_INFO(
    get_node()->get_logger(),
    "LeaderSyncGravityCompensationController cleaned up successfully.");
  return CallbackReturn::SUCCESS;
}

controller_interface::CallbackReturn LeaderSyncGravityCompensationController::on_error(
  const rclcpp_lifecycle::State & /*previous_state*/)
{
  RCLCPP_ERROR(get_node()->get_logger(), "Error occurred in LeaderSyncGravityCompensationController.");
  return CallbackReturn::ERROR;
}

controller_interface::CallbackReturn LeaderSyncGravityCompensationController::on_shutdown(
  const rclcpp_lifecycle::State & /*previous_state*/)
{
  RCLCPP_INFO(get_node()->get_logger(), "Shutting down LeaderSyncGravityCompensationController.");
  return CallbackReturn::SUCCESS;
}

std::string LeaderSyncGravityCompensationController::formatVector(const std::vector<double> & vec)
{
  std::ostringstream oss;
  for (size_t i = 0; i < vec.size(); ++i) {
    oss << vec[i];
    if (i != vec.size() - 1) {
      oss << ", ";
    }
  }
  return oss.str();
}

}  // namespace omy_leader_sync_controller

#include "pluginlib/class_list_macros.hpp"

PLUGINLIB_EXPORT_CLASS(
  omy_leader_sync_controller::LeaderSyncGravityCompensationController,
  controller_interface::ControllerInterface)
